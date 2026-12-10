// Unit tests for the histogram and the shm ring (no test framework; asserts).
#include "common/histogram.hpp"
#include "media/message.hpp"
#include "media/shm_ring.hpp"

#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <string>
#include <thread>
#include <unistd.h>
#include <vector>

#define CHECK(cond)                                                                    \
  do {                                                                                 \
    if (!(cond)) {                                                                     \
      std::fprintf(stderr, "%s:%d: CHECK failed: %s\n", __FILE__, __LINE__, #cond);    \
      std::exit(1);                                                                    \
    }                                                                                  \
  } while (0)

using namespace c3;

void test_histogram_buckets() {
  // Buckets are contiguous and every value lands inside its bucket.
  for (int b = 0; b + 1 < Histogram::kBuckets; ++b)
    CHECK(Histogram::bucket_high(b) + 1 == Histogram::bucket_low(b + 1));
  for (uint64_t v : {0ull, 1ull, 127ull, 128ull, 129ull, 255ull, 256ull, 1000ull,
                     123456789ull, 1ull << 40}) {
    const int b = Histogram::bucket_of(v);
    CHECK(Histogram::bucket_low(b) <= v && v <= Histogram::bucket_high(b));
  }
}

void test_histogram_percentiles() {
  Histogram h;
  for (uint64_t v = 1; v <= 10000; ++v)
    h.record(v);
  CHECK(h.count() == 10000);
  CHECK(h.min() == 1 && h.max() == 10000);
  const uint64_t p50 = h.percentile(0.5);
  CHECK(p50 >= 4900 && p50 <= 5100);
  const uint64_t p99 = h.percentile(0.99);
  CHECK(p99 >= 9800 && p99 <= 10000);
  Histogram g;
  g.merge(h);
  g.merge(h);
  CHECK(g.count() == 20000 && g.percentile(0.5) == p50);
}

struct ReaderResult {
  uint64_t msgs = 0, lost = 0, corrupt = 0;
};

ReaderResult read_all(const std::string &name, int idx, uint64_t total,
                      std::atomic<int> &ready) {
  shm::Subscriber sub;
  sub.init(name, idx);
  ready.fetch_add(1);
  ReaderResult r;
  uint64_t expected = 0;
  bool done = false;
  while (!done) {
    sub.poll(
        [&](const uint8_t *m, size_t len) {
          const MsgHeader h = read_header(m);
          if (h.flags & kFlagEnd) {
            done = true;
            return;
          }
          if (h.seq > expected)
            r.lost += h.seq - expected;
          expected = h.seq + 1;
          if (!verify_payload(m, len, h.seq))
            ++r.corrupt;
          ++r.msgs;
        },
        64);
  }
  (void)total;
  return r;
}

void run_ring(shm::Policy policy, uint64_t total, size_t msg_size, int readers,
              std::vector<ReaderResult> &out) {
  const std::string name = "/c3-test-" + std::to_string(getpid()) + "-" +
                           std::to_string(int(policy));
  shm::Publisher pub;
  pub.init(name, msg_size, 1024, policy);
  std::atomic<int> ready{0};
  out.assign(size_t(readers), {});
  std::vector<std::thread> ts;
  for (int i = 0; i < readers; ++i)
    ts.emplace_back([&, i] { out[size_t(i)] = read_all(name, i, total, ready); });
  while (ready.load() < readers)
    std::this_thread::yield();
  for (uint64_t s = 0; s < total;) {
    if (pub.publish(msg_size, [&](uint8_t *d) { fill_message(d, msg_size, s, 0, 0, 0); }) ==
        PubResult::Ok)
      ++s;
  }
  while (pub.publish(msg_size, [&](uint8_t *d) {
           fill_message(d, msg_size, total, 0, 0, kFlagEnd);
         }) != PubResult::Ok) {
  }
  for (auto &t : ts)
    t.join();
}

void test_ring_block_is_lossless() {
  std::vector<ReaderResult> rs;
  const uint64_t total = 2'000'000;
  run_ring(shm::Policy::Block, total, 128, 3, rs);
  for (auto &r : rs) {
    CHECK(r.msgs == total);
    CHECK(r.lost == 0);
    CHECK(r.corrupt == 0);
  }
}

void test_ring_overwrite_never_tears() {
  std::vector<ReaderResult> rs;
  const uint64_t total = 2'000'000;
  run_ring(shm::Policy::Overwrite, total, 512, 2, rs);
  for (auto &r : rs) {
    CHECK(r.corrupt == 0);           // seqlock must reject torn reads
    CHECK(r.msgs + r.lost <= total); // accounting is consistent
    CHECK(r.msgs > 0);
  }
}

int main() {
  test_histogram_buckets();
  test_histogram_percentiles();
  test_ring_block_is_lossless();
  test_ring_overwrite_never_tears();
  std::puts("test_core: all passed");
  return 0;
}
