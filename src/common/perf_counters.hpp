// In-process hardware counters via perf_event_open, user space only, so it works
// with kernel.perf_event_paranoid = 2. Counters that the CPU or kernel refuse are
// reported as missing instead of failing the run.
#pragma once

#include <array>
#include <cstdint>
#include <cstring>
#include <linux/perf_event.h>
#include <sys/ioctl.h>
#include <sys/syscall.h>
#include <unistd.h>

namespace c3 {

class PerfCounters {
public:
  static constexpr int kCount = 4;
  static constexpr std::array<const char *, kCount> kNames = {
      "cycles", "instructions", "llc_miss", "dtlb_miss"};

  struct Sample {
    std::array<uint64_t, kCount> v{};
    std::array<bool, kCount> ok{};
  };

  PerfCounters() = default;
  PerfCounters(const PerfCounters &) = delete;
  PerfCounters &operator=(const PerfCounters &) = delete;
  ~PerfCounters() {
    for (int fd : fds_)
      if (fd >= 0)
        close(fd);
  }

  // Opens the counters for the calling thread. Returns how many opened.
  int open() {
    const std::array<std::pair<uint32_t, uint64_t>, kCount> events = {{
        {PERF_TYPE_HARDWARE, PERF_COUNT_HW_CPU_CYCLES},
        {PERF_TYPE_HARDWARE, PERF_COUNT_HW_INSTRUCTIONS},
        {PERF_TYPE_HARDWARE, PERF_COUNT_HW_CACHE_MISSES},
        {PERF_TYPE_HW_CACHE, PERF_COUNT_HW_CACHE_DTLB |
                                 (PERF_COUNT_HW_CACHE_OP_READ << 8) |
                                 (PERF_COUNT_HW_CACHE_RESULT_MISS << 16)},
    }};
    int opened = 0;
    for (int i = 0; i < kCount; ++i) {
      perf_event_attr attr;
      std::memset(&attr, 0, sizeof(attr));
      attr.size = sizeof(attr);
      attr.type = events[i].first;
      attr.config = events[i].second;
      attr.exclude_kernel = 1;
      attr.exclude_hv = 1;
      attr.disabled = 1;
      fds_[i] = int(syscall(SYS_perf_event_open, &attr, 0, -1, -1, 0));
      if (fds_[i] >= 0)
        ++opened;
    }
    return opened;
  }

  void start() {
    for (int fd : fds_)
      if (fd >= 0) {
        ioctl(fd, PERF_EVENT_IOC_RESET, 0);
        ioctl(fd, PERF_EVENT_IOC_ENABLE, 0);
      }
  }

  Sample read() const {
    Sample s;
    for (int i = 0; i < kCount; ++i) {
      uint64_t value = 0;
      if (fds_[i] >= 0 && ::read(fds_[i], &value, sizeof(value)) == sizeof(value)) {
        s.v[i] = value;
        s.ok[i] = true;
      }
    }
    return s;
  }

private:
  std::array<int, kCount> fds_{-1, -1, -1, -1};
};

} // namespace c3
