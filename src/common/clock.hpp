// Time sources: TSC for the hot path, CLOCK_REALTIME for cross-process start times.
#pragma once

#include <cstdint>
#include <ctime>
#include <x86intrin.h>

namespace c3 {

inline uint64_t rdtsc() { return __rdtsc(); }

// rdtscp waits for earlier instructions to finish; use it to end a timed region.
inline uint64_t rdtscp() {
  unsigned aux;
  return __rdtscp(&aux);
}

inline uint64_t clock_ns(clockid_t id) {
  timespec ts{};
  clock_gettime(id, &ts);
  return uint64_t(ts.tv_sec) * 1'000'000'000ull + uint64_t(ts.tv_nsec);
}

inline uint64_t realtime_ns() { return clock_ns(CLOCK_REALTIME); }
inline uint64_t monotonic_ns() { return clock_ns(CLOCK_MONOTONIC_RAW); }

// Measures TSC ticks per second against CLOCK_MONOTONIC_RAW.
inline double calibrate_tsc_hz(uint64_t window_ns = 100'000'000) {
  const uint64_t t0 = monotonic_ns();
  const uint64_t c0 = rdtsc();
  while (monotonic_ns() - t0 < window_ns) {
  }
  const uint64_t t1 = monotonic_ns();
  const uint64_t c1 = rdtsc();
  return double(c1 - c0) * 1e9 / double(t1 - t0);
}

// Converts TSC ticks to nanoseconds with a fixed calibration.
class TscClock {
public:
  explicit TscClock(double hz) : hz_(hz), ns_per_tick_(1e9 / hz) {}
  double hz() const { return hz_; }
  uint64_t to_ns(uint64_t ticks) const {
    return uint64_t(double(ticks) * ns_per_tick_);
  }
  uint64_t from_ns(uint64_t ns) const { return uint64_t(double(ns) * hz_ / 1e9); }

private:
  double hz_;
  double ns_per_tick_;
};

// Keeps the compiler from deleting a computation whose result is unused.
template <class T> inline void do_not_optimize(T const &value) {
  asm volatile("" : : "r,m"(value) : "memory");
}
inline void clobber_memory() { asm volatile("" : : : "memory"); }

} // namespace c3
