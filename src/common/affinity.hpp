// Pins the calling thread to one CPU.
#pragma once

#include <pthread.h>
#include <sched.h>
#include <stdexcept>
#include <string>

namespace c3 {

inline void pin_to_cpu(int cpu) {
  if (cpu < 0)
    throw std::runtime_error("refusing to run unpinned: give a CPU");
  cpu_set_t set;
  CPU_ZERO(&set);
  CPU_SET(cpu, &set);
  if (int rc = pthread_setaffinity_np(pthread_self(), sizeof(set), &set);
      rc != 0)
    throw std::runtime_error("pthread_setaffinity_np(" + std::to_string(cpu) +
                             ") failed: " + std::to_string(rc));
}

inline int current_cpu() { return sched_getcpu(); }

} // namespace c3
