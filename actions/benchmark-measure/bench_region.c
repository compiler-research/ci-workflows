/* bench_region.c: the region API of benchmark-measure, and with
 * -DBENCH_ALLOC its malloc-family counter. See docs/benchmarks.md.
 *
 *   void bench_region_begin(const char *name);
 *   void bench_region_end(long ops);
 *
 * A harness declares both weak and calls them around the code it measures;
 * unpreloaded, they are null and the harness skips them. Calls with one
 * name add up, also when another region came between, so a harness may
 * open and close a region around every call and keep its set-up outside.
 * The counter is BENCH_COUNTER's:
 *
 *   callgrind  instrumentation on inside regions; the region's Ir are in
 *              the dump callgrind writes, named after it, when the name
 *              changes or the process ends
 *   time       CLOCK_MONOTONIC nanoseconds
 *   alloc      (libbench_alloc.so only) allocations and requested bytes of
 *              every thread while a region is open, and the bytes they
 *              keep: live (usable) bytes at the region's end minus at its
 *              start, which a free of an older block makes negative
 *
 * One line per name goes to the file BENCH_OUT names, appended with one
 * write(2) and tagged with the pid, so that a child that inherits the
 * variables cannot clobber its parent's lines:
 *
 *   pid <TAB> counter <TAB> name <TAB> ops <TAB> value [<TAB> more]
 *
 * where alloc's value is the count, and more its bytes and the retained
 * bytes. A name that comes again after another gets a line again, which
 * benchmark-measure adds to its earlier ones.
 *
 * For callgrind the value is "-": callgrind's dump has it. With the time
 * counter, the process's exit adds its peak RSS (VmHWM, of this program
 * alone: getrusage's ru_maxrss keeps the high-water mark of the process
 * that forked it), in bytes:
 *
 *   pid <TAB> rss <TAB> - <TAB> 1 <TAB> bytes
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <malloc.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#if __has_include(<valgrind/callgrind.h>)
#include <valgrind/callgrind.h>
#else /* No valgrind here: counter callgrind is not available. */
#define BENCH_NO_CALLGRIND 1
#define CALLGRIND_START_INSTRUMENTATION
#define CALLGRIND_STOP_INSTRUMENTATION
#define CALLGRIND_DUMP_STATS_AT(name) ((void)(name))
#endif

#define MAX_NAME 200

enum counter { C_NONE, C_CALLGRIND, C_TIME, C_ALLOC };

static enum counter Counter;
static char Name[MAX_NAME + 1];
static long Ops;      /* of Name, so far */
static int64_t Value; /* of Name, so far: ns */
static int64_t Start;

#ifdef BENCH_ALLOC
/* Why atomics: ORC's worker threads allocate while a region is open. */
static int Active;
static int64_t Count, Bytes, Live, Retained, LiveAtBegin;
#endif

static int64_t now_ns(void) {
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return (int64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

/* At load: a process that opens no region (a start-up) is still timed. */
__attribute__((constructor)) static void setup(void) {
  const char *c = getenv("BENCH_COUNTER");
  if (!c)
    return;
  if (!strcmp(c, "callgrind")) {
#ifndef BENCH_NO_CALLGRIND
    Counter = C_CALLGRIND;
#endif
  } else if (!strcmp(c, "time"))
    Counter = C_TIME;
#ifdef BENCH_ALLOC
  else if (!strcmp(c, "alloc"))
    Counter = C_ALLOC;
#endif
}

/* No malloc here: it may run inside the interposer's process exit. */
static void emit(void) {
  const char *out = getenv("BENCH_OUT");
  static const char *names[] = {"", "callgrind", "time", "alloc"};
  char line[512];
  int n;
  if (!Name[0] || !Ops)
    return;
  if (Counter == C_CALLGRIND) {
    CALLGRIND_DUMP_STATS_AT(Name);
    n = snprintf(line, sizeof line, "%d\t%s\t%s\t%ld\t-\n", (int)getpid(),
                 names[Counter], Name, Ops);
  }
#ifdef BENCH_ALLOC
  else if (Counter == C_ALLOC)
    n = snprintf(line, sizeof line,
                 "%d\t%s\t%s\t%ld\t%lld\t%lld\t%lld\n", (int)getpid(),
                 names[Counter], Name, Ops,
                 (long long)__atomic_load_n(&Count, __ATOMIC_RELAXED),
                 (long long)__atomic_load_n(&Bytes, __ATOMIC_RELAXED),
                 (long long)Retained);
#endif
  else
    n = snprintf(line, sizeof line, "%d\t%s\t%s\t%ld\t%lld\n", (int)getpid(),
                 names[Counter], Name, Ops, (long long)Value);
  if (out && n > 0 && n < (int)sizeof line) {
    int fd = open(out, O_WRONLY | O_APPEND | O_CREAT | O_CLOEXEC, 0600);
    if (fd >= 0) {
      ssize_t w = write(fd, line, (size_t)n);
      (void)w;
      close(fd);
    }
  }
  Name[0] = 0;
  Ops = 0;
  Value = 0;
#ifdef BENCH_ALLOC
  __atomic_store_n(&Count, 0, __ATOMIC_RELAXED);
  __atomic_store_n(&Bytes, 0, __ATOMIC_RELAXED);
  Retained = 0;
#endif
}

void bench_region_begin(const char *name) {
  if (Counter == C_NONE)
    return;
  if (strncmp(Name, name, MAX_NAME)) {
    emit();
    strncpy(Name, name, MAX_NAME);
    Name[MAX_NAME] = 0;
  }
  switch (Counter) {
  case C_CALLGRIND:
    CALLGRIND_START_INSTRUMENTATION;
    break;
  case C_TIME:
    Start = now_ns();
    break;
#ifdef BENCH_ALLOC
  case C_ALLOC:
    LiveAtBegin = __atomic_load_n(&Live, __ATOMIC_SEQ_CST);
    __atomic_store_n(&Active, 1, __ATOMIC_SEQ_CST);
    break;
#endif
  default:
    break;
  }
}

void bench_region_end(long ops) {
  switch (Counter) {
  case C_CALLGRIND:
    CALLGRIND_STOP_INSTRUMENTATION;
    break;
  case C_TIME:
    Value += now_ns() - Start;
    break;
#ifdef BENCH_ALLOC
  case C_ALLOC:
    __atomic_store_n(&Active, 0, __ATOMIC_SEQ_CST);
    Retained += __atomic_load_n(&Live, __ATOMIC_SEQ_CST) - LiveAtBegin;
    break;
#endif
  default:
    return;
  }
  Ops += ops;
}

/* The process's peak RSS in bytes, from /proc/self/status; -1 if none. No
 * malloc: as emit. */
static long long peak_rss(void) {
  static char buf[4096];
  int fd = open("/proc/self/status", O_RDONLY | O_CLOEXEC);
  ssize_t n = fd < 0 ? -1 : read(fd, buf, sizeof buf - 1);
  char *p;
  if (fd >= 0)
    close(fd);
  if (n <= 0)
    return -1;
  buf[n] = 0;
  p = strstr(buf, "\nVmHWM:");
  return p ? atoll(p + 7) * 1024 : -1;
}

__attribute__((destructor)) static void bench_region_fini(void) {
#ifdef BENCH_ALLOC
  __atomic_store_n(&Active, 0, __ATOMIC_SEQ_CST);
#endif
  if (Counter != C_NONE)
    emit();
  if (Counter == C_TIME) {
    const char *out = getenv("BENCH_OUT");
    long long rss = peak_rss();
    char line[128];
    int n = snprintf(line, sizeof line, "%d\trss\t-\t1\t%lld\n",
                     (int)getpid(), rss);
    int fd = out && rss > 0 && n > 0 && n < (int)sizeof line
                 ? open(out, O_WRONLY | O_APPEND | O_CREAT | O_CLOEXEC, 0600)
                 : -1;
    if (fd >= 0) {
      ssize_t w = write(fd, line, (size_t)n);
      (void)w;
      close(fd);
    }
  }
}

#ifdef BENCH_ALLOC
/* The interposer. dlsym may allocate before the real functions are known:
 * those few blocks come from a static arena and are never freed. */
static void *(*real_malloc)(size_t);
static void *(*real_calloc)(size_t, size_t);
static void *(*real_realloc)(void *, size_t);
static void (*real_free)(void *);
static void *(*real_aligned_alloc)(size_t, size_t);
static int (*real_posix_memalign)(void **, size_t, size_t);
static void *(*real_memalign)(size_t, size_t);
static __thread int Inside;
static char Arena[1 << 16];
static size_t ArenaUsed;

static int in_arena(void *p) {
  return (char *)p >= Arena && (char *)p < Arena + sizeof Arena;
}

static void *arena(size_t n) {
  size_t at = (ArenaUsed + 15) & ~(size_t)15;
  if (at + n > sizeof Arena)
    return NULL;
  ArenaUsed = at + n;
  return Arena + at;
}

static void resolve(void) {
  if (real_malloc)
    return;
  Inside = 1;
  real_calloc = dlsym(RTLD_NEXT, "calloc");
  real_realloc = dlsym(RTLD_NEXT, "realloc");
  real_free = dlsym(RTLD_NEXT, "free");
  real_aligned_alloc = dlsym(RTLD_NEXT, "aligned_alloc");
  real_posix_memalign = dlsym(RTLD_NEXT, "posix_memalign");
  real_memalign = dlsym(RTLD_NEXT, "memalign");
  real_malloc = dlsym(RTLD_NEXT, "malloc");
  Inside = 0;
}

static void counted(void *p, size_t n) {
  if (!p)
    return;
  __atomic_add_fetch(&Live, (int64_t)malloc_usable_size(p), __ATOMIC_RELAXED);
  if (__atomic_load_n(&Active, __ATOMIC_RELAXED)) {
    __atomic_add_fetch(&Count, 1, __ATOMIC_RELAXED);
    __atomic_add_fetch(&Bytes, (int64_t)n, __ATOMIC_RELAXED);
  }
}

static void released(void *p) {
  if (p && !in_arena(p))
    __atomic_sub_fetch(&Live, (int64_t)malloc_usable_size(p), __ATOMIC_RELAXED);
}

void *malloc(size_t n) {
  void *p;
  if (Inside || !real_malloc) {
    if (Inside)
      return arena(n);
    resolve();
  }
  p = real_malloc(n);
  counted(p, n);
  return p;
}

void *calloc(size_t k, size_t n) {
  void *p;
  if (Inside || !real_calloc) {
    if (Inside) {
      p = n && k > (size_t)-1 / n ? NULL : arena(k * n);
      return p; /* static: already zero */
    }
    resolve();
  }
  p = real_calloc(k, n);
  counted(p, k * n);
  return p;
}

void *realloc(void *old, size_t n) {
  void *p;
  if (in_arena(old)) {
    size_t left = (size_t)(Arena + sizeof Arena - (char *)old);
    p = malloc(n);
    if (p)
      memcpy(p, old, n < left ? n : left);
    return p;
  }
  resolve();
  released(old);
  p = real_realloc(old, n);
  if (p)
    counted(p, n);
  else if (old && n)
    /* Failed: the old block is still live. */
    __atomic_add_fetch(&Live, (int64_t)malloc_usable_size(old),
                       __ATOMIC_RELAXED);
  return p;
}

void free(void *p) {
  if (!p || in_arena(p))
    return;
  resolve();
  released(p);
  real_free(p);
}

void *aligned_alloc(size_t a, size_t n) {
  void *p;
  resolve();
  p = real_aligned_alloc(a, n);
  counted(p, n);
  return p;
}

void *memalign(size_t a, size_t n) {
  void *p;
  resolve();
  p = real_memalign(a, n);
  counted(p, n);
  return p;
}

int posix_memalign(void **out, size_t a, size_t n) {
  int r;
  resolve();
  r = real_posix_memalign(out, a, n);
  if (!r)
    counted(*out, n);
  return r;
}
#endif
