// c3_membench: memory-hierarchy benchmarks (plan phases 1 and 2).
//
//   c3_membench bw      --cpu C [--sizes LIST] [--kernels read,write,copy,nt_write]
//   c3_membench lat     --cpu C [--sizes LIST] [--order random|seq] [--pages thp|4k]
//   c3_membench scale   --cpus LIST [--size BYTES] [--kernel read|write|nt_write] --placement NAME
//   c3_membench shmwrite --cpu C [--size BYTES] [--create LIST] [--methods LIST]
//   c3_membench chunk   --cpu C [--size BYTES] [--chunks LIST] [--methods LIST] [--patterns copy,stage]
//   c3_membench quick   --cpu C          (inventory self-test, prints JSON)
//
// Every mode prints CSV to stdout:
//   test,method,size_bytes,threads,placement,page,metric,min,median,max,reps
#include "common/affinity.hpp"
#include "common/clock.hpp"

#include <algorithm>
#include <atomic>
#include <barrier>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <functional>
#include <immintrin.h>
#include <iostream>
#include <map>
#include <numeric>
#include <random>
#include <sstream>
#include <stdexcept>
#include <string>
#include <sys/ipc.h>
#include <sys/mman.h>
#include <sys/shm.h>
#include <thread>
#include <unistd.h>
#include <vector>

namespace c3 {
namespace {

// ---------- arguments ----------
std::map<std::string, std::string> g_args;

std::string arg(const std::string &k, const std::string &def) {
  auto it = g_args.find(k);
  return it == g_args.end() ? def : it->second;
}

std::vector<std::string> split(const std::string &s) {
  std::vector<std::string> out;
  std::stringstream ss(s);
  std::string item;
  while (std::getline(ss, item, ','))
    if (!item.empty())
      out.push_back(item);
  return out;
}

uint64_t parse_size(const std::string &s) {
  char *end = nullptr;
  double v = std::strtod(s.c_str(), &end);
  std::string unit = end;
  if (unit == "K" || unit == "KiB")
    v *= 1024;
  else if (unit == "M" || unit == "MiB")
    v *= 1024 * 1024;
  else if (unit == "G" || unit == "GiB")
    v *= 1024.0 * 1024 * 1024;
  return uint64_t(v);
}

std::vector<uint64_t> default_sizes() {
  std::vector<uint64_t> v;
  for (uint64_t s = 4096; s <= (4ull << 30); s *= 2)
    v.push_back(s);
  // Extra points around the cache-size cliffs.
  for (uint64_t s : {24ull << 10, 48ull << 10, 768ull << 10, 1536ull << 10,
                     24ull << 20, 48ull << 20, 96ull << 20})
    v.push_back(s);
  std::sort(v.begin(), v.end());
  return v;
}

std::vector<uint64_t> sizes_arg() {
  const std::string s = arg("sizes", "");
  if (s.empty())
    return default_sizes();
  std::vector<uint64_t> v;
  for (auto &x : split(s))
    v.push_back(parse_size(x));
  return v;
}

// ---------- memory ----------
struct Buffer {
  uint8_t *p = nullptr;
  size_t n = 0;
  explicit Buffer(size_t bytes, bool huge = true) : n(bytes) {
    p = static_cast<uint8_t *>(mmap(nullptr, n, PROT_READ | PROT_WRITE,
                                    MAP_PRIVATE | MAP_ANONYMOUS, -1, 0));
    if (p == MAP_FAILED)
      throw std::runtime_error("mmap failed");
    madvise(p, n, huge ? MADV_HUGEPAGE : MADV_NOHUGEPAGE);
    std::memset(p, 1, n); // pre-fault
  }
  ~Buffer() { munmap(p, n); }
  Buffer(const Buffer &) = delete;
  Buffer &operator=(const Buffer &) = delete;
};

// ---------- stats ----------
struct Stats {
  double min, median, max;
  int reps;
};

Stats stats_of(std::vector<double> v) {
  std::sort(v.begin(), v.end());
  return {v.front(), v[v.size() / 2], v.back(), int(v.size())};
}

void print_header() {
  std::printf("test,method,size_bytes,threads,placement,page,metric,min,median,max,reps\n");
}

void print_row(const std::string &test, const std::string &method, uint64_t size,
               int threads, const std::string &placement, const std::string &page,
               const std::string &metric, const Stats &s) {
  std::printf("%s,%s,%llu,%d,%s,%s,%s,%.4f,%.4f,%.4f,%d\n", test.c_str(),
              method.c_str(), (unsigned long long)size, threads, placement.c_str(),
              page.c_str(), metric.c_str(), s.min, s.median, s.max, s.reps);
  std::fflush(stdout);
}

// ---------- kernels (AVX-512 where available) ----------
uint64_t k_read(const uint8_t *p, size_t n) {
#ifdef __AVX512F__
  __m512i a0 = _mm512_setzero_si512(), a1 = a0, a2 = a0, a3 = a0;
  for (size_t i = 0; i + 256 <= n; i += 256) {
    a0 = _mm512_add_epi64(a0, _mm512_load_si512(p + i));
    a1 = _mm512_add_epi64(a1, _mm512_load_si512(p + i + 64));
    a2 = _mm512_add_epi64(a2, _mm512_load_si512(p + i + 128));
    a3 = _mm512_add_epi64(a3, _mm512_load_si512(p + i + 192));
  }
  return _mm512_reduce_add_epi64(
      _mm512_add_epi64(_mm512_add_epi64(a0, a1), _mm512_add_epi64(a2, a3)));
#else
  uint64_t s = 0;
  for (size_t i = 0; i + 8 <= n; i += 8) {
    uint64_t w;
    std::memcpy(&w, p + i, 8);
    s += w;
  }
  return s;
#endif
}

void k_write(uint8_t *p, size_t n) {
#ifdef __AVX512F__
  const __m512i v = _mm512_set1_epi64(0x0101010101010101ll);
  for (size_t i = 0; i + 256 <= n; i += 256) {
    _mm512_store_si512(p + i, v);
    _mm512_store_si512(p + i + 64, v);
    _mm512_store_si512(p + i + 128, v);
    _mm512_store_si512(p + i + 192, v);
  }
#else
  std::memset(p, 1, n);
#endif
}

void k_nt_write(uint8_t *p, size_t n) {
#ifdef __AVX512F__
  const __m512i v = _mm512_set1_epi64(0x0101010101010101ll);
  for (size_t i = 0; i + 256 <= n; i += 256) {
    _mm512_stream_si512(reinterpret_cast<__m512i *>(p + i), v);
    _mm512_stream_si512(reinterpret_cast<__m512i *>(p + i + 64), v);
    _mm512_stream_si512(reinterpret_cast<__m512i *>(p + i + 128), v);
    _mm512_stream_si512(reinterpret_cast<__m512i *>(p + i + 192), v);
  }
  _mm_sfence();
#else
  std::memset(p, 1, n);
#endif
}

void k_copy(uint8_t *dst, const uint8_t *src, size_t n) {
#ifdef __AVX512F__
  for (size_t i = 0; i + 256 <= n; i += 256) {
    __m512i a = _mm512_load_si512(src + i), b = _mm512_load_si512(src + i + 64),
            c = _mm512_load_si512(src + i + 128), d = _mm512_load_si512(src + i + 192);
    _mm512_store_si512(dst + i, a);
    _mm512_store_si512(dst + i + 64, b);
    _mm512_store_si512(dst + i + 128, c);
    _mm512_store_si512(dst + i + 192, d);
  }
#else
  std::memcpy(dst, src, n);
#endif
}

// Runs fn enough times that one repetition takes >= 20 ms; returns seconds per call.
std::vector<double> time_reps(const std::function<void()> &fn, int reps) {
  fn(); // warm-up
  const uint64_t t0 = monotonic_ns();
  fn();
  const uint64_t one = std::max<uint64_t>(1, monotonic_ns() - t0);
  const uint64_t inner = std::max<uint64_t>(1, 20'000'000 / one);
  std::vector<double> out;
  for (int r = 0; r < reps; ++r) {
    const uint64_t a = monotonic_ns();
    for (uint64_t i = 0; i < inner; ++i)
      fn();
    out.push_back(double(monotonic_ns() - a) / 1e9 / double(inner));
  }
  return out;
}

std::vector<double> to_gbps(const std::vector<double> &secs, double bytes) {
  std::vector<double> v;
  for (double s : secs)
    v.push_back(bytes / s / 1e9);
  return v;
}

// ---------- bw ----------
void mode_bw() {
  pin_to_cpu(std::stoi(arg("cpu", "-1")));
  const int reps = std::stoi(arg("reps", "5"));
  const auto kernels = split(arg("kernels", "read,write,copy,nt_write"));
  print_header();
  for (uint64_t size : sizes_arg()) {
    size = std::max<uint64_t>(size & ~uint64_t(255), 256);
    Buffer a(size), b(size);
    for (const auto &k : kernels) {
      std::vector<double> secs;
      double bytes = double(size);
      if (k == "read")
        secs = time_reps([&] { do_not_optimize(k_read(a.p, size)); }, reps);
      else if (k == "write")
        secs = time_reps([&] { k_write(a.p, size); clobber_memory(); }, reps);
      else if (k == "nt_write")
        secs = time_reps([&] { k_nt_write(a.p, size); clobber_memory(); }, reps);
      else if (k == "copy") {
        secs = time_reps([&] { k_copy(b.p, a.p, size); clobber_memory(); }, reps);
        bytes = 2.0 * double(size); // read + write traffic
      } else
        throw std::runtime_error("unknown kernel " + k);
      print_row("bw", k, size, 1, "cpu" + arg("cpu", "?"), "thp", "GB/s",
                stats_of(to_gbps(secs, bytes)));
    }
  }
}

// ---------- lat (pointer chasing) ----------
void mode_lat() {
  pin_to_cpu(std::stoi(arg("cpu", "-1")));
  const bool random = arg("order", "random") == "random";
  const std::string pages = arg("pages", "thp");
  const int reps = std::stoi(arg("reps", "5"));
  print_header();
  std::mt19937_64 rng(42);
  for (uint64_t size : sizes_arg()) {
    const size_t lines = std::max<size_t>(2, size / 64);
    Buffer buf(lines * 64, pages == "thp");
    // One pointer per cache line, forming a single cycle (Sattolo's algorithm).
    std::vector<size_t> order(lines);
    std::iota(order.begin(), order.end(), size_t(0));
    if (random)
      for (size_t i = lines - 1; i > 0; --i)
        std::swap(order[i], order[std::uniform_int_distribution<size_t>(0, i - 1)(rng)]);
    auto *base = buf.p;
    if (random) {
      for (size_t i = 0; i < lines; ++i)
        *reinterpret_cast<void **>(base + order[i] * 64) =
            base + order[(i + 1) % lines] * 64;
    } else {
      for (size_t i = 0; i < lines; ++i)
        *reinterpret_cast<void **>(base + i * 64) = base + ((i + 1) % lines) * 64;
    }
    const uint64_t loads = std::max<uint64_t>(lines * 4, 20'000'000);
    std::vector<double> ns;
    void *p = base;
    for (int r = 0; r < reps + 1; ++r) {
      const uint64_t t0 = monotonic_ns();
      for (uint64_t i = 0; i < loads; ++i)
        p = *static_cast<void **>(p);
      const uint64_t t1 = monotonic_ns();
      if (r > 0)
        ns.push_back(double(t1 - t0) / double(loads));
    }
    do_not_optimize(p);
    print_row("lat", random ? "random" : "seq", size, 1, "cpu" + arg("cpu", "?"), pages,
              "ns/load", stats_of(ns));
  }
}

// ---------- scale ----------
void mode_scale() {
  std::vector<int> cpus;
  for (auto &c : split(arg("cpus", "")))
    cpus.push_back(std::stoi(c));
  if (cpus.empty())
    throw std::runtime_error("scale needs --cpus");
  const uint64_t size = parse_size(arg("size", "1G")) & ~uint64_t(4095);
  const std::string kernel = arg("kernel", "read");
  const int reps = std::stoi(arg("reps", "5"));
  const int t = int(cpus.size());
  const size_t slice = (size / size_t(t)) & ~size_t(255);
  Buffer buf(size);
  std::barrier sync(t + 1);
  std::atomic<bool> stop{false};
  std::vector<std::thread> threads;
  for (int i = 0; i < t; ++i)
    threads.emplace_back([&, i] {
      pin_to_cpu(cpus[size_t(i)]);
      uint8_t *p = buf.p + size_t(i) * slice;
      for (;;) {
        sync.arrive_and_wait(); // start
        if (stop.load())
          return;
        if (kernel == "read")
          do_not_optimize(k_read(p, slice));
        else if (kernel == "write")
          k_write(p, slice);
        else
          k_nt_write(p, slice);
        sync.arrive_and_wait(); // end
      }
    });
  std::vector<double> gbps;
  for (int r = 0; r < reps + 1; ++r) {
    sync.arrive_and_wait();
    const uint64_t t0 = monotonic_ns();
    sync.arrive_and_wait();
    const uint64_t t1 = monotonic_ns();
    if (r > 0)
      gbps.push_back(double(slice) * t / (double(t1 - t0) / 1e9) / 1e9);
  }
  stop = true;
  sync.arrive_and_wait();
  for (auto &th : threads)
    th.join();
  print_header();
  print_row("scale", kernel, size, t, arg("placement", "custom"), "thp", "GB/s",
            stats_of(gbps));
}

// ---------- shmwrite (phase 2) ----------
struct Region {
  uint8_t *p = nullptr;
  size_t n = 0;
  int fd = -1;
  std::function<void()> release;
};

Region make_region(const std::string &how, size_t n, bool populate) {
  Region r;
  r.n = n;
  const int pop = populate ? MAP_POPULATE : 0;
  if (how == "shm_open" || how == "memfd") {
    const std::string name = "/c3-membench-" + std::to_string(getpid());
    int fd = how == "shm_open" ? shm_open(name.c_str(), O_CREAT | O_RDWR | O_TRUNC, 0600)
                               : memfd_create("c3-membench", 0);
    if (fd < 0 || ftruncate(fd, off_t(n)) != 0)
      throw std::runtime_error(how + " failed");
    void *p = mmap(nullptr, n, PROT_READ | PROT_WRITE, MAP_SHARED | pop, fd, 0);
    if (p == MAP_FAILED)
      throw std::runtime_error("mmap failed");
    r.p = static_cast<uint8_t *>(p);
    r.fd = fd;
    r.release = [p, n, fd, how, name] {
      munmap(p, n);
      close(fd);
      if (how == "shm_open")
        shm_unlink(name.c_str());
    };
  } else if (how == "sysv") {
    int id = shmget(IPC_PRIVATE, n, IPC_CREAT | 0600);
    if (id < 0)
      throw std::runtime_error("shmget failed");
    void *p = shmat(id, nullptr, 0);
    shmctl(id, IPC_RMID, nullptr); // destroyed after detach
    r.p = static_cast<uint8_t *>(p);
    r.release = [p] { shmdt(p); };
  } else if (how == "anon_shared") {
    void *p = mmap(nullptr, n, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS | pop,
                   -1, 0);
    if (p == MAP_FAILED)
      throw std::runtime_error("mmap failed");
    r.p = static_cast<uint8_t *>(p);
    r.release = [p, n] { munmap(p, n); };
  } else if (how == "hugetlb") {
    void *p = mmap(nullptr, n, PROT_READ | PROT_WRITE,
                   MAP_SHARED | MAP_ANONYMOUS | MAP_HUGETLB | pop, -1, 0);
    if (p == MAP_FAILED)
      throw std::runtime_error("MAP_HUGETLB failed (no huge pages reserved?)");
    r.p = static_cast<uint8_t *>(p);
    r.release = [p, n] { munmap(p, n); };
  } else {
    throw std::runtime_error("unknown --create " + how);
  }
  return r;
}

void w_byte(uint8_t *p, size_t n) {
#pragma clang loop vectorize(disable) unroll(disable)
  for (size_t i = 0; i < n; ++i)
    p[i] = 1;
}
void w_u64(uint8_t *p, size_t n) {
  auto *q = reinterpret_cast<uint64_t *>(p);
#pragma clang loop vectorize(disable) unroll(disable)
  for (size_t i = 0; i < n / 8; ++i)
    q[i] = 0x0101010101010101ull;
}
void w_u64_unroll8(uint8_t *p, size_t n) {
  auto *q = reinterpret_cast<uint64_t *>(p);
  const uint64_t v = 0x0101010101010101ull;
#pragma clang loop vectorize(disable) unroll(disable)
  for (size_t i = 0; i + 8 <= n / 8; i += 8) {
    q[i] = v; q[i + 1] = v; q[i + 2] = v; q[i + 3] = v;
    q[i + 4] = v; q[i + 5] = v; q[i + 6] = v; q[i + 7] = v;
  }
}
void w_autovec(uint8_t *p, size_t n) {
  auto *q = reinterpret_cast<uint64_t *>(p);
  for (size_t i = 0; i < n / 8; ++i)
    q[i] = 0x0101010101010101ull;
}
void w_chunked_l1(uint8_t *p, size_t n) {
  constexpr size_t chunk = 16 * 1024;
  for (size_t off = 0; off < n; off += chunk)
    w_autovec(p + off, std::min(chunk, n - off));
}
void w_memset(uint8_t *p, size_t n) { std::memset(p, 1, n); }
void w_fill(uint8_t *p, size_t n) { std::fill(p, p + n, uint8_t(1)); }
void w_avx2(uint8_t *p, size_t n) {
  const __m256i v = _mm256_set1_epi8(1);
  for (size_t i = 0; i + 32 <= n; i += 32)
    _mm256_store_si256(reinterpret_cast<__m256i *>(p + i), v);
}
void w_rep_stosb(uint8_t *p, size_t n) {
  asm volatile("rep stosb" : "+D"(p), "+c"(n) : "a"(1) : "memory");
}

const std::map<std::string, void (*)(uint8_t *, size_t)> kWriteMethods = {
    {"byte_loop", w_byte},       {"u64_loop", w_u64},     {"u64_unroll8", w_u64_unroll8},
    {"autovec", w_autovec},      {"chunked_l1", w_chunked_l1}, {"memset", w_memset},
    {"std_fill", w_fill},        {"avx2", w_avx2},        {"avx512", k_write},
    {"avx512_nt", k_nt_write},   {"rep_stosb", w_rep_stosb},
};

void mode_shmwrite() {
  pin_to_cpu(std::stoi(arg("cpu", "-1")));
  const size_t size = parse_size(arg("size", "256M")) & ~size_t(4095);
  const int reps = std::stoi(arg("reps", "5"));
  std::string all;
  for (auto &[k, _] : kWriteMethods)
    all += k + ",";
  const auto methods = split(arg("methods", all + "pwrite"));
  const auto creates = split(arg("create", "shm_open,memfd,sysv,anon_shared"));
  std::vector<uint8_t> src(1 << 20, 1);
  print_header();
  for (const auto &how : creates) {
    for (const auto &m : methods) {
      // First touch: fresh region, page faults included.
      std::vector<double> first;
      for (int r = 0; r < std::max(1, reps / 2); ++r) {
        Region reg = make_region(how, size, false);
        const uint64_t t0 = monotonic_ns();
        if (m == "pwrite") {
          if (reg.fd < 0) {
            reg.release();
            goto next_method;
          }
          for (size_t off = 0; off < size; off += src.size())
            if (pwrite(reg.fd, src.data(), std::min(src.size(), size - off), off_t(off)) < 0)
              throw std::runtime_error("pwrite failed");
        } else {
          kWriteMethods.at(m)(reg.p, size);
        }
        first.push_back(double(size) / (double(monotonic_ns() - t0) / 1e9) / 1e9);
        reg.release();
      }
      {
        // Steady state: pre-faulted region, no page faults.
        Region reg = make_region(how, size, true);
        std::memset(reg.p, 0, size);
        std::vector<double> secs;
        if (m == "pwrite")
          secs = time_reps(
              [&] {
                for (size_t off = 0; off < size; off += src.size())
                  if (pwrite(reg.fd, src.data(), std::min(src.size(), size - off),
                             off_t(off)) < 0)
                    throw std::runtime_error("pwrite failed");
              },
              reps);
        else
          secs = time_reps([&] { kWriteMethods.at(m)(reg.p, size); clobber_memory(); },
                           reps);
        reg.release();
        print_row("shmwrite_first_touch", m, size, 1, how, "4k", "GB/s", stats_of(first));
        print_row("shmwrite_steady", m, size, 1, how, "4k", "GB/s",
                  stats_of(to_gbps(secs, double(size))));
      }
    next_method:;
    }
  }
}

// ---------- chunk: how the chunk size of a copy into shm matters ----------
// Moves `size` bytes into a shm segment, `chunk` bytes per call.
//   pattern copy  : source is a big buffer in DRAM; per-call overhead shows at
//                   small chunks.
//   pattern stage : a producer fills a chunk-sized scratch buffer, then copies
//                   it into shm. Small chunks stay in L1/L2; large ones spill.
void c_memcpy(uint8_t *d, const uint8_t *s, size_t n) { std::memcpy(d, s, n); }
void c_avx512(uint8_t *d, const uint8_t *s, size_t n) { k_copy(d, s, n); }
void c_avx512_nt(uint8_t *d, const uint8_t *s, size_t n) {
#ifdef __AVX512F__
  for (size_t i = 0; i + 256 <= n; i += 256) {
    __m512i a = _mm512_load_si512(s + i), b = _mm512_load_si512(s + i + 64),
            c = _mm512_load_si512(s + i + 128), e = _mm512_load_si512(s + i + 192);
    _mm512_stream_si512(reinterpret_cast<__m512i *>(d + i), a);
    _mm512_stream_si512(reinterpret_cast<__m512i *>(d + i + 64), b);
    _mm512_stream_si512(reinterpret_cast<__m512i *>(d + i + 128), c);
    _mm512_stream_si512(reinterpret_cast<__m512i *>(d + i + 192), e);
  }
  _mm_sfence();
#else
  std::memcpy(d, s, n);
#endif
}
void c_rep_movsb(uint8_t *d, const uint8_t *s, size_t n) {
  asm volatile("rep movsb" : "+D"(d), "+S"(s), "+c"(n) : : "memory");
}

const std::map<std::string, void (*)(uint8_t *, const uint8_t *, size_t)> kCopyMethods = {
    {"memcpy", c_memcpy},
    {"avx512", c_avx512},
    {"avx512_nt", c_avx512_nt},
    {"rep_movsb", c_rep_movsb},
};

void mode_chunk() {
  pin_to_cpu(std::stoi(arg("cpu", "-1")));
  const size_t size = parse_size(arg("size", "256M")) & ~size_t(4095);
  const int reps = std::stoi(arg("reps", "5"));
  std::vector<size_t> chunks;
  for (auto &c : split(arg("chunks", "256,1K,4K,16K,32K,64K,256K,1M,4M,16M,64M")))
    chunks.push_back(parse_size(c));
  std::string all;
  for (auto &[k, _] : kCopyMethods)
    all += k + ",";
  const auto methods = split(arg("methods", all));
  const auto patterns = split(arg("patterns", "copy,stage"));

  Region dst = make_region("shm_open", size, true);
  std::memset(dst.p, 0, size);
  Buffer src(size);
  print_header();
  for (const auto &pattern : patterns)
    for (const auto &m : methods) {
      auto copy = kCopyMethods.at(m);
      for (size_t chunk : chunks) {
        if (chunk > size || chunk % 256)
          continue;
        Buffer scratch(chunk);
        std::vector<double> secs;
        if (pattern == "copy")
          secs = time_reps(
              [&] {
                for (size_t off = 0; off + chunk <= size; off += chunk)
                  copy(dst.p + off, src.p + off, chunk);
                clobber_memory();
              },
              reps);
        else
          secs = time_reps(
              [&] {
                for (size_t off = 0; off + chunk <= size; off += chunk) {
                  k_write(scratch.p, chunk); // the producer writes its chunk
                  copy(dst.p + off, scratch.p, chunk);
                }
                clobber_memory();
              },
              reps);
        print_row("chunk_" + pattern, m, chunk, 1, "shm_open", "4k", "GB/s",
                  stats_of(to_gbps(secs, double(size))));
      }
    }
  dst.release();
}

// ---------- quick (inventory self-test) ----------
void mode_quick() {
  pin_to_cpu(std::stoi(arg("cpu", "-1")));
  const double hz = calibrate_tsc_hz();
  const size_t size = 1ull << 30;
  Buffer a(size);
  auto bw = stats_of(to_gbps(time_reps([&] { do_not_optimize(k_read(a.p, size)); }, 3),
                             double(size)));
  // Random chase over 256 MiB: DRAM latency.
  const size_t lines = (256ull << 20) / 64;
  std::vector<size_t> order(lines);
  std::iota(order.begin(), order.end(), size_t(0));
  std::mt19937_64 rng(1);
  for (size_t i = lines - 1; i > 0; --i)
    std::swap(order[i], order[std::uniform_int_distribution<size_t>(0, i - 1)(rng)]);
  for (size_t i = 0; i < lines; ++i)
    *reinterpret_cast<void **>(a.p + order[i] * 64) = a.p + order[(i + 1) % lines] * 64;
  void *p = a.p;
  const uint64_t loads = 20'000'000;
  const uint64_t t0 = monotonic_ns();
  for (uint64_t i = 0; i < loads; ++i)
    p = *static_cast<void **>(p);
  const double ns = double(monotonic_ns() - t0) / double(loads);
  do_not_optimize(p);
  std::printf("{\"tsc_hz\":%.0f,\"read_bw_1g_gbps\":%.2f,\"dram_latency_ns\":%.1f}\n", hz,
              bw.median, ns);
}

} // namespace
} // namespace c3

int main(int argc, char **argv) {
  if (argc < 2) {
    std::fprintf(stderr, "usage: c3_membench bw|lat|scale|shmwrite|chunk|quick [--key value]...\n");
    return 2;
  }
  const std::string mode = argv[1];
  for (int i = 2; i + 1 < argc; i += 2)
    c3::g_args[std::string(argv[i]).substr(2)] = argv[i + 1];
  try {
    if (mode == "bw")
      c3::mode_bw();
    else if (mode == "lat")
      c3::mode_lat();
    else if (mode == "scale")
      c3::mode_scale();
    else if (mode == "shmwrite")
      c3::mode_shmwrite();
    else if (mode == "chunk")
      c3::mode_chunk();
    else if (mode == "quick")
      c3::mode_quick();
    else
      throw std::runtime_error("unknown mode " + mode);
  } catch (const std::exception &e) {
    std::fprintf(stderr, "c3_membench: %s\n", e.what());
    return 1;
  }
  return 0;
}
