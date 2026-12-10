// Log-linear latency histogram (HdrHistogram-style), fixed size, no allocation
// while recording. Values below 128 are exact; above that each power of two is
// split into 64 buckets, so the relative error is under 1.6%.
#pragma once

#include <algorithm>
#include <array>
#include <bit>
#include <cstdint>
#include <cstdio>
#include <limits>

namespace c3 {

class Histogram {
public:
  static constexpr int kLinear = 128;           // exact buckets [0, 128)
  static constexpr int kSub = 64;               // buckets per power of two
  static constexpr int kMaxShift = 40;          // covers values up to ~2^46
  static constexpr int kBuckets = kLinear + kMaxShift * kSub;

  static constexpr int bucket_of(uint64_t v) {
    if (v < uint64_t(kLinear))
      return int(v);
    const int msb = 63 - std::countl_zero(v);
    const int shift = msb - 6;
    if (shift > kMaxShift)
      return kBuckets - 1;
    const int mant = int(v >> shift); // in [64, 127]
    return kLinear + (shift - 1) * kSub + (mant - kSub);
  }

  static constexpr uint64_t bucket_low(int b) {
    if (b < kLinear)
      return uint64_t(b);
    const int shift = (b - kLinear) / kSub + 1;
    const uint64_t mant = uint64_t((b - kLinear) % kSub + kSub);
    return mant << shift;
  }

  static constexpr uint64_t bucket_high(int b) {
    if (b < kLinear)
      return uint64_t(b);
    const int shift = (b - kLinear) / kSub + 1;
    const uint64_t mant = uint64_t((b - kLinear) % kSub + kSub);
    return ((mant + 1) << shift) - 1;
  }

  void record(uint64_t v) {
    ++counts_[bucket_of(v)];
    ++total_;
    min_ = std::min(min_, v);
    max_ = std::max(max_, v);
    sum_ += v;
  }

  void merge(const Histogram &o) {
    for (int i = 0; i < kBuckets; ++i)
      counts_[i] += o.counts_[i];
    total_ += o.total_;
    min_ = std::min(min_, o.min_);
    max_ = std::max(max_, o.max_);
    sum_ += o.sum_;
  }

  void reset() { *this = Histogram{}; }

  uint64_t count() const { return total_; }
  uint64_t min() const { return total_ ? min_ : 0; }
  uint64_t max() const { return max_; }
  double mean() const { return total_ ? double(sum_) / double(total_) : 0.0; }

  // Value at quantile q in [0, 1]; reports the bucket's upper bound, clamped to max.
  uint64_t percentile(double q) const {
    if (total_ == 0)
      return 0;
    const uint64_t rank = std::max<uint64_t>(1, uint64_t(q * double(total_) + 0.5));
    uint64_t seen = 0;
    for (int i = 0; i < kBuckets; ++i) {
      seen += counts_[i];
      if (seen >= rank)
        return std::min(bucket_high(i), max_);
    }
    return max_;
  }

  // Writes non-empty buckets as CSV rows: low_ns,high_ns,count.
  void write_csv(std::FILE *f) const {
    std::fprintf(f, "low_ns,high_ns,count\n");
    for (int i = 0; i < kBuckets; ++i)
      if (counts_[i])
        std::fprintf(f, "%llu,%llu,%llu\n", (unsigned long long)bucket_low(i),
                     (unsigned long long)bucket_high(i),
                     (unsigned long long)counts_[i]);
  }

private:
  std::array<uint64_t, kBuckets> counts_{};
  uint64_t total_ = 0;
  uint64_t min_ = std::numeric_limits<uint64_t>::max();
  uint64_t max_ = 0;
  uint64_t sum_ = 0;
};

} // namespace c3
