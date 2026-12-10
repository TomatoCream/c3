// The "shm" medium: one single-writer, multi-reader broadcast ring per writer,
// in a POSIX shared-memory segment (/dev/shm, RAM-backed tmpfs, never disk).
//
// Layout:
//   RingHeader: constants | write_seq | ready | reader cursors[kMaxReaders]
//               (each group on its own 64-byte cache line)
//   slots[slot_count]: SlotHeader{ver, len} then the message. A slot is
//               16 + msg_size bytes rounded up to `slot_align` (16, 32, 64,
//               128, ...). Below 64, several small messages share a cache
//               line; above 64, a slot never shares the adjacent-line
//               prefetcher's 128-byte pair with its neighbour.
//
// Commit modes (how the writer hands messages to readers):
//   slot  - every slot carries a version: 2*seq+1 while the writer fills it,
//           2*seq+2 once published. Readers poll the next slot's version, so
//           every message is one hand-off of that slot's cache line.
//   batch - the writer fills `batch` slots, then publishes them all with one
//           store to write_seq. Readers poll write_seq and then read every
//           slot up to it. Fewer hand-offs; a message may wait for its batch
//           (the writer also flushes whenever it has nothing more to send).
//
// Slow-reader policies:
//   block     - the writer refuses to reuse a slot until every active reader
//               has moved past it (lossless, like Aeron's back pressure).
//   overwrite - the writer never waits. Readers copy the message out, then
//               re-check that it was not overwritten meanwhile (seqlock); if it
//               was, they count the loss and skip ahead.
#pragma once

#include "media/message.hpp"

#include <atomic>
#include <cerrno>
#include <cstdint>
#include <cstring>
#include <fcntl.h>
#include <stdexcept>
#include <string>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <vector>

namespace c3::shm {

inline constexpr uint64_t kMagic = 0x3230474e49523343ull; // "C3RING02"
inline constexpr int kMaxReaders = 64;

enum class Policy : uint32_t { Block = 0, Overwrite = 1 };
enum class Commit : uint32_t { Slot = 0, Batch = 1 };

inline Policy parse_policy(const std::string &s) {
  if (s == "block")
    return Policy::Block;
  if (s == "overwrite")
    return Policy::Overwrite;
  throw std::runtime_error("unknown shm policy: " + s);
}

inline Commit parse_commit(const std::string &s) {
  if (s == "slot")
    return Commit::Slot;
  if (s == "batch")
    return Commit::Batch;
  throw std::runtime_error("unknown shm commit mode: " + s);
}

struct Config {
  size_t msg_size = 64;
  uint64_t slot_count = 4096; // power of two
  uint64_t slot_align = 64;   // power of two, >= 16
  Policy policy = Policy::Block;
  Commit commit = Commit::Slot;
  uint32_t batch = 1; // messages per commit in batch mode
};

struct alignas(64) ReaderCursor {
  std::atomic<uint64_t> next_seq;
  std::atomic<uint32_t> active;
};

struct alignas(64) RingHeader {
  uint64_t magic;
  uint32_t version;
  Policy policy;
  uint64_t slot_size;
  uint64_t slot_count;
  uint64_t msg_size;
  Commit commit;
  uint32_t batch;
  alignas(64) std::atomic<uint64_t> write_seq;
  alignas(64) std::atomic<uint32_t> ready;
  ReaderCursor readers[kMaxReaders];
};
static_assert(sizeof(RingHeader) % 64 == 0);

struct SlotHeader {
  std::atomic<uint64_t> ver;
  uint32_t len;
  uint32_t pad;
};
static_assert(sizeof(SlotHeader) == 16);

inline bool is_pow2(uint64_t v) { return v && !(v & (v - 1)); }

inline uint64_t slot_size_for(size_t msg_size, uint64_t align) {
  return (sizeof(SlotHeader) + msg_size + align - 1) & ~(align - 1);
}

inline std::string errno_str() { return std::strerror(errno); }

// A mapped shared-memory segment. The creator unlinks it on destruction.
class Segment {
public:
  Segment() = default;
  Segment(const Segment &) = delete;
  Segment &operator=(const Segment &) = delete;
  ~Segment() {
    if (base_)
      munmap(base_, size_);
    if (owner_ && !name_.empty())
      shm_unlink(name_.c_str());
  }

  void create(const std::string &name, size_t size) {
    name_ = name;
    owner_ = true;
    size_ = size;
    shm_unlink(name.c_str()); // leftover from a crashed run
    int fd = shm_open(name.c_str(), O_CREAT | O_EXCL | O_RDWR, 0600);
    if (fd < 0)
      throw std::runtime_error("shm_open(" + name + "): " + errno_str());
    if (ftruncate(fd, off_t(size)) != 0) {
      close(fd);
      throw std::runtime_error("ftruncate: " + errno_str());
    }
    map(fd);
    // Pre-fault every page for writing so the run never takes a page fault.
    std::memset(base_, 0, size_);
  }

  void open(const std::string &name) {
    name_ = name;
    int fd = shm_open(name.c_str(), O_RDWR, 0600);
    if (fd < 0)
      throw std::runtime_error("shm_open(" + name + "): " + errno_str());
    struct stat st{};
    fstat(fd, &st);
    size_ = size_t(st.st_size);
    map(fd);
  }

  uint8_t *base() const { return base_; }
  size_t size() const { return size_; }

private:
  void map(int fd) {
    void *p = mmap(nullptr, size_, PROT_READ | PROT_WRITE,
                   MAP_SHARED | MAP_POPULATE, fd, 0);
    close(fd);
    if (p == MAP_FAILED)
      throw std::runtime_error("mmap: " + errno_str());
    base_ = static_cast<uint8_t *>(p);
  }

  std::string name_;
  bool owner_ = false;
  uint8_t *base_ = nullptr;
  size_t size_ = 0;
};

inline std::string segment_name(const std::string &run_id, int writer_id) {
  return "/c3-" + run_id + "-w" + std::to_string(writer_id);
}

class Publisher {
public:
  void init(const std::string &name, const Config &c) {
    if (!is_pow2(c.slot_count))
      throw std::runtime_error("ring slots must be a power of two");
    if (!is_pow2(c.slot_align) || c.slot_align < 16)
      throw std::runtime_error("slot alignment must be a power of two >= 16");
    if (c.commit == Commit::Batch && (c.batch == 0 || c.batch * 2 > c.slot_count))
      throw std::runtime_error("batch must be in [1, slots / 2]");
    slot_size_ = slot_size_for(c.msg_size, c.slot_align);
    mask_ = c.slot_count - 1;
    slot_count_ = c.slot_count;
    policy_ = c.policy;
    commit_ = c.commit;
    batch_ = c.commit == Commit::Batch ? c.batch : 1;
    seg_.create(name, sizeof(RingHeader) + c.slot_count * slot_size_);
    hdr_ = reinterpret_cast<RingHeader *>(seg_.base());
    slots_ = seg_.base() + sizeof(RingHeader);
    hdr_->magic = kMagic;
    hdr_->version = 2;
    hdr_->policy = c.policy;
    hdr_->slot_size = slot_size_;
    hdr_->slot_count = c.slot_count;
    hdr_->msg_size = c.msg_size;
    hdr_->commit = commit_;
    hdr_->batch = batch_;
    hdr_->write_seq.store(0, std::memory_order_relaxed);
    hdr_->ready.store(1, std::memory_order_release);
  }

  template <class Fill> PubResult publish(size_t len, Fill &&fill) {
    const uint64_t s = seq_;
    if (policy_ == Policy::Block && s - cached_min_ >= slot_count_) {
      flush(); // readers can only move on to what is published
      cached_min_ = min_reader_seq(s);
      if (s - cached_min_ >= slot_count_)
        return PubResult::BackPressured;
    }
    auto *slot = reinterpret_cast<SlotHeader *>(slots_ + (s & mask_) * slot_size_);
    if (commit_ == Commit::Slot) {
      slot->ver.store(2 * s + 1, std::memory_order_relaxed);
      std::atomic_thread_fence(std::memory_order_release);
      slot->len = uint32_t(len);
      fill(reinterpret_cast<uint8_t *>(slot + 1));
      slot->ver.store(2 * s + 2, std::memory_order_release);
      hdr_->write_seq.store(s + 1, std::memory_order_release);
      seq_ = s + 1;
    } else {
      slot->len = uint32_t(len);
      fill(reinterpret_cast<uint8_t *>(slot + 1));
      seq_ = s + 1;
      if (++pending_ >= batch_)
        flush();
    }
    return PubResult::Ok;
  }

  // Publishes a partly filled batch. Cheap when there is nothing pending.
  void flush() {
    if (pending_) {
      hdr_->write_seq.store(seq_, std::memory_order_release);
      pending_ = 0;
    }
  }

  uint64_t seq() const { return seq_; }

private:
  uint64_t min_reader_seq(uint64_t current) const {
    uint64_t m = current;
    for (auto &r : hdr_->readers)
      if (r.active.load(std::memory_order_acquire))
        m = std::min(m, r.next_seq.load(std::memory_order_acquire));
    return m;
  }

  Segment seg_;
  RingHeader *hdr_ = nullptr;
  uint8_t *slots_ = nullptr;
  uint64_t slot_size_ = 0, slot_count_ = 0, mask_ = 0;
  Policy policy_ = Policy::Block;
  Commit commit_ = Commit::Slot;
  uint32_t batch_ = 1, pending_ = 0;
  uint64_t seq_ = 0;
  uint64_t cached_min_ = 0;
};

class Subscriber {
public:
  void init(const std::string &name, int reader_index) {
    if (reader_index < 0 || reader_index >= kMaxReaders)
      throw std::runtime_error("reader index out of range");
    seg_.open(name);
    hdr_ = reinterpret_cast<RingHeader *>(seg_.base());
    if (hdr_->magic != kMagic || !hdr_->ready.load(std::memory_order_acquire))
      throw std::runtime_error("segment " + name + " is not an initialised ring");
    slot_size_ = hdr_->slot_size;
    slot_count_ = hdr_->slot_count;
    mask_ = slot_count_ - 1;
    policy_ = hdr_->policy;
    commit_ = hdr_->commit;
    batch_ = hdr_->batch;
    cursor_ = &hdr_->readers[reader_index];
    next_ = hdr_->write_seq.load(std::memory_order_acquire);
    avail_ = next_;
    cursor_->next_seq.store(next_, std::memory_order_relaxed);
    cursor_->active.store(1, std::memory_order_release);
    copy_buf_.resize(hdr_->msg_size + 64);
  }

  ~Subscriber() {
    if (cursor_)
      cursor_->active.store(0, std::memory_order_release);
  }

  // Calls handler(const uint8_t* msg, size_t len) for up to `limit` messages.
  template <class Handler> int poll(Handler &&handler, int limit) {
    return commit_ == Commit::Slot ? poll_slot(handler, limit) : poll_batch(handler, limit);
  }

private:
  uint8_t *slots() const { return seg_.base() + sizeof(RingHeader); }
  SlotHeader *slot_at(uint64_t seq) const {
    return reinterpret_cast<SlotHeader *>(slots() + (seq & mask_) * slot_size_);
  }

  template <class Handler> int poll_slot(Handler &handler, int limit) {
    int n = 0;
    while (n < limit) {
      auto *slot = slot_at(next_);
      const uint64_t want = 2 * next_ + 2;
      const uint64_t v1 = slot->ver.load(std::memory_order_acquire);
      if (v1 < want)
        break; // not published yet
      if (v1 > want) {
        skip_lapped();
        continue;
      }
      const uint32_t len = slot->len;
      const auto *msg = reinterpret_cast<const uint8_t *>(slot + 1);
      if (policy_ == Policy::Overwrite) {
        std::memcpy(copy_buf_.data(), msg, len);
        std::atomic_thread_fence(std::memory_order_acquire);
        if (slot->ver.load(std::memory_order_relaxed) != v1) {
          skip_lapped();
          continue;
        }
        handler(copy_buf_.data(), size_t(len));
      } else {
        handler(msg, size_t(len));
        cursor_->next_seq.store(next_ + 1, std::memory_order_release);
      }
      ++next_;
      ++n;
    }
    return n;
  }

  template <class Handler> int poll_batch(Handler &handler, int limit) {
    if (next_ >= avail_) {
      avail_ = hdr_->write_seq.load(std::memory_order_acquire);
      if (next_ >= avail_)
        return 0;
    }
    int n = 0;
    while (n < limit && next_ < avail_) {
      auto *slot = slot_at(next_);
      const uint32_t len = slot->len;
      const auto *msg = reinterpret_cast<const uint8_t *>(slot + 1);
      if (policy_ == Policy::Overwrite) {
        std::memcpy(copy_buf_.data(), msg, len);
        std::atomic_thread_fence(std::memory_order_acquire);
        // The writer may already be filling slots up to write_seq + batch - 1
        // without having published them; our slot is safe only if it is not
        // among those.
        const uint64_t w = hdr_->write_seq.load(std::memory_order_relaxed);
        if (next_ + slot_count_ < w + batch_) {
          skip_lapped();
          continue;
        }
        handler(copy_buf_.data(), size_t(len));
      } else {
        handler(msg, size_t(len));
      }
      ++next_;
      ++n;
    }
    // One cursor update per poll, not per message.
    if (policy_ == Policy::Block && n)
      cursor_->next_seq.store(next_, std::memory_order_release);
    return n;
  }

  void skip_lapped() {
    const uint64_t w = hdr_->write_seq.load(std::memory_order_acquire);
    // Jump to the oldest slot that is still safe, with a little margin.
    const uint64_t margin = slot_count_ / 8 + batch_;
    uint64_t target = w + batch_ > slot_count_ ? w + batch_ - slot_count_ + margin : next_ + 1;
    if (target <= next_)
      target = next_ + 1;
    next_ = target;
    if (avail_ < next_)
      avail_ = next_; // re-read write_seq on the next poll
  }

  Segment seg_;
  RingHeader *hdr_ = nullptr;
  ReaderCursor *cursor_ = nullptr;
  uint64_t slot_size_ = 0, slot_count_ = 0, mask_ = 0;
  Policy policy_ = Policy::Block;
  Commit commit_ = Commit::Slot;
  uint32_t batch_ = 1;
  uint64_t next_ = 0;
  uint64_t avail_ = 0;
  std::vector<uint8_t> copy_buf_;
};

} // namespace c3::shm
