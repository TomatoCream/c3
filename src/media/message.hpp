// Wire format shared by every medium: a 24-byte header, then a payload whose
// every byte is (seq & 0xff). Readers check the payload to catch torn or
// corrupted messages.
#pragma once

#include <cstddef>
#include <cstdint>
#include <cstring>

namespace c3 {

struct MsgHeader {
  uint64_t seq;
  uint64_t stamp_tsc; // when the message was (or, when paced, should have been) sent
  uint32_t writer_id;
  uint32_t flags;
};
static_assert(sizeof(MsgHeader) == 24);

inline constexpr uint32_t kFlagEnd = 1;
inline constexpr size_t kMinMsgSize = 32;

enum class PubResult { Ok, BackPressured, NotConnected, Error };

inline void fill_message(uint8_t *dst, size_t len, uint64_t seq, uint64_t stamp,
                         uint32_t writer, uint32_t flags) {
  const MsgHeader h{seq, stamp, writer, flags};
  std::memcpy(dst, &h, sizeof(h));
  std::memset(dst + sizeof(h), int(seq & 0xff), len - sizeof(h));
}

inline MsgHeader read_header(const uint8_t *msg) {
  MsgHeader h;
  std::memcpy(&h, msg, sizeof(h));
  return h;
}

// True when every payload byte equals (seq & 0xff). Reads 8 bytes at a time so
// the compiler vectorises it; this is the reader's "touch every byte" work.
inline bool verify_payload(const uint8_t *msg, size_t len, uint64_t seq) {
  const uint8_t *p = msg + sizeof(MsgHeader);
  const size_t n = len - sizeof(MsgHeader);
  const uint64_t want = 0x0101010101010101ull * (seq & 0xff);
  uint64_t diff = 0;
  size_t i = 0;
  for (; i + 8 <= n; i += 8) {
    uint64_t w;
    std::memcpy(&w, p + i, 8);
    diff |= w ^ want;
  }
  for (; i < n; ++i)
    diff |= uint64_t(p[i] ^ uint8_t(want));
  return diff == 0;
}

} // namespace c3
