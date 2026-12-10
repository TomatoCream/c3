// The "aeron_ipc" and "aeron_udp" media, through Aeron's C client.
// The C API is used (not the C++ client library) because it has a stable ABI
// and this project builds with libc++.
//
// The client runs in "agent invoker" mode: no background conductor thread;
// the worker calls do_work() itself, so every thread stays on its pinned core.
#pragma once

extern "C" {
#include <aeronc.h>
}

#include "common/clock.hpp"
#include "media/message.hpp"

#include <stdexcept>
#include <string>
#include <vector>

namespace c3::aeron {

inline std::string err(const std::string &what) {
  return what + ": " + aeron_errmsg();
}

class Client {
public:
  Client() = default;
  Client(const Client &) = delete;
  Client &operator=(const Client &) = delete;
  ~Client() {
    if (client_)
      aeron_close(client_);
    if (ctx_)
      aeron_context_close(ctx_);
  }

  void init(const std::string &dir) {
    if (aeron_context_init(&ctx_) < 0)
      throw std::runtime_error(err("aeron_context_init"));
    aeron_context_set_dir(ctx_, dir.c_str());
    aeron_context_set_use_conductor_agent_invoker(ctx_, true);
    aeron_context_set_pre_touch_mapped_memory(ctx_, true);
    if (aeron_init(&client_, ctx_) < 0)
      throw std::runtime_error(err("aeron_init"));
    if (aeron_start(client_) < 0)
      throw std::runtime_error(err("aeron_start"));
  }

  int do_work() { return aeron_main_do_work(client_); }
  aeron_t *get() const { return client_; }

private:
  aeron_context_t *ctx_ = nullptr;
  aeron_t *client_ = nullptr;
};

class Publisher {
public:
  ~Publisher() {
    if (pub_)
      aeron_exclusive_publication_close(pub_, nullptr, nullptr);
  }

  void init(Client &client, const std::string &channel, int32_t stream_id,
            size_t msg_size) {
    client_ = &client;
    aeron_async_add_exclusive_publication_t *async = nullptr;
    if (aeron_async_add_exclusive_publication(&async, client.get(), channel.c_str(),
                                              stream_id) < 0)
      throw std::runtime_error(err("add publication " + channel));
    for (;;) {
      client.do_work();
      const int rc = aeron_async_add_exclusive_publication_poll(&pub_, async);
      if (rc == 1)
        break;
      if (rc < 0)
        throw std::runtime_error(err("add publication poll " + channel));
    }
    aeron_publication_constants_t c{};
    aeron_exclusive_publication_constants(pub_, &c);
    max_payload_ = c.max_payload_length;
    max_message_ = c.max_message_length;
    term_length_ = c.term_buffer_length;
    if (msg_size > max_message_)
      throw std::runtime_error("message larger than Aeron max message length");
    staging_.resize(msg_size);
  }

  // tryClaim (zero copy) when the message fits in one frame, otherwise offer.
  template <class Fill> PubResult publish(size_t len, Fill &&fill) {
    int64_t rc;
    if (len <= max_payload_) {
      aeron_buffer_claim_t claim;
      rc = aeron_exclusive_publication_try_claim(pub_, len, &claim);
      if (rc > 0) {
        fill(claim.data);
        aeron_buffer_claim_commit(&claim);
        return PubResult::Ok;
      }
    } else {
      fill(staging_.data());
      rc = aeron_exclusive_publication_offer(pub_, staging_.data(), len, nullptr,
                                             nullptr);
      if (rc > 0)
        return PubResult::Ok;
    }
    if (rc == AERON_PUBLICATION_BACK_PRESSURED || rc == AERON_PUBLICATION_ADMIN_ACTION)
      return PubResult::BackPressured;
    if (rc == AERON_PUBLICATION_NOT_CONNECTED)
      return PubResult::NotConnected;
    return PubResult::Error;
  }

  bool connected() const { return aeron_exclusive_publication_is_connected(pub_); }
  size_t max_payload() const { return max_payload_; }
  size_t term_length() const { return term_length_; }

private:
  Client *client_ = nullptr;
  aeron_exclusive_publication_t *pub_ = nullptr;
  size_t max_payload_ = 0, max_message_ = 0, term_length_ = 0;
  std::vector<uint8_t> staging_;
};

class Subscriber {
public:
  using Fn = void (*)(void *ctx, const uint8_t *msg, size_t len);

  ~Subscriber() {
    if (sub_)
      aeron_subscription_close(sub_, nullptr, nullptr);
    if (assembler_)
      aeron_fragment_assembler_delete(assembler_);
  }

  void init(Client &client, const std::string &channel, int32_t stream_id,
            bool fragmented) {
    aeron_async_add_subscription_t *async = nullptr;
    if (aeron_async_add_subscription(&async, client.get(), channel.c_str(), stream_id,
                                     nullptr, nullptr, nullptr, nullptr) < 0)
      throw std::runtime_error(err("add subscription " + channel));
    for (;;) {
      client.do_work();
      const int rc = aeron_async_add_subscription_poll(&sub_, async);
      if (rc == 1)
        break;
      if (rc < 0)
        throw std::runtime_error(err("add subscription poll " + channel));
    }
    if (fragmented &&
        aeron_fragment_assembler_create(&assembler_, &Subscriber::deliver, this) < 0)
      throw std::runtime_error(err("fragment assembler"));
  }

  int image_count() const { return aeron_subscription_image_count(sub_); }

  // Calls handler(const uint8_t* msg, size_t len) for each whole message.
  template <class Handler> int poll(Handler &handler, int limit) {
    fn_ = [](void *ctx, const uint8_t *m, size_t l) {
      (*static_cast<Handler *>(ctx))(m, l);
    };
    ctx_ = &handler;
    if (assembler_)
      return aeron_subscription_poll(sub_, aeron_fragment_assembler_handler, assembler_,
                                     size_t(limit));
    return aeron_subscription_poll(sub_, &Subscriber::deliver, this, size_t(limit));
  }

private:
  static void deliver(void *clientd, const uint8_t *buf, size_t len, aeron_header_t *) {
    auto *self = static_cast<Subscriber *>(clientd);
    self->fn_(self->ctx_, buf, len);
  }

  aeron_subscription_t *sub_ = nullptr;
  aeron_fragment_assembler_t *assembler_ = nullptr;
  Fn fn_ = nullptr;
  void *ctx_ = nullptr;
};

inline std::string ipc_channel() { return "aeron:ipc"; }

inline std::string udp_channel(const std::string &host, int port) {
  return "aeron:udp?endpoint=" + host + ":" + std::to_string(port);
}

} // namespace c3::aeron
