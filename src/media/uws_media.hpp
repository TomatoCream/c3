// The "uws" medium: WebSocket over TCP.
//
// Writer: a uWebSockets (uWS) server, one per writer, on port base + id.
//   Every connected reader gets every message (binary frames). The writer
//   drives the uWS event loop itself with non-blocking passes (us_pump.c), so
//   it can busy-spin like the other media. `batch` messages are corked into
//   one write per reader.
// Reader: a minimal RFC 6455 client (uWS ships no client): one TCP socket,
//   non-blocking recv, frames parsed in place. Server frames are unmasked;
//   the reader never sends anything after the handshake.
#pragma once

#include "media/message.hpp"

#include <App.h>

#include <algorithm>
#include <arpa/inet.h>
#include <cerrno>
#include <cstring>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <stdexcept>
#include <string>
#include <sys/socket.h>
#include <unistd.h>
#include <fcntl.h>
#include <vector>

extern "C" int c3_us_loop_pump(struct us_loop_t *loop);

namespace c3::uws {

class Publisher {
public:
  struct PerSocket {};
  using WS = uWS::WebSocket<false, true, PerSocket>;

  void init(const std::string &host, int port, size_t msg_size, uint32_t batch,
            size_t max_backpressure) {
    msg_size_ = msg_size;
    batch_ = std::max<uint32_t>(1, batch);
    max_bp_ = max_backpressure;
    staging_.resize(msg_size * batch_);
    loop_ = reinterpret_cast<us_loop_t *>(uWS::Loop::get());
    app_ = std::make_unique<uWS::App>();
    uWS::App::WebSocketBehavior<PerSocket> b{};
    b.compression = uWS::DISABLED;
    b.maxPayloadLength = 64 * 1024 * 1024;
    b.idleTimeout = 0; // no idle timeout: the reader never sends
    b.maxBackpressure = 0; // unlimited; we apply our own limit before sending
    b.closeOnBackpressureLimit = false;
    b.sendPingsAutomatically = false;
    b.open = [this](WS *ws) { clients_.push_back(ws); };
    b.close = [this](WS *ws, int, std::string_view) {
      clients_.erase(std::remove(clients_.begin(), clients_.end(), ws), clients_.end());
    };
    app_->ws<PerSocket>("/*", std::move(b));
    app_->listen(host, port, [this](us_listen_socket_t *ls) { listen_ = ls; });
    if (!listen_)
      throw std::runtime_error("uWS could not listen on " + host + ":" + std::to_string(port));
    us_loop_integrate(loop_);
  }

  int pump() { return c3_us_loop_pump(loop_); }

  size_t clients() const { return clients_.size(); }

  size_t max_buffered() const {
    size_t m = 0;
    for (WS *ws : clients_)
      m = std::max<size_t>(m, ws->getBufferedAmount());
    return m;
  }

  template <class Fill> PubResult publish(size_t len, Fill &&fill) {
    const size_t buffered = max_buffered();
    if (buffered) {
      pump(); // let the loop drain sockets that hit their kernel buffer
      if (max_buffered() > max_bp_)
        return PubResult::BackPressured;
    }
    fill(staging_.data() + size_t(pending_) * msg_size_);
    lens_[pending_ % kMaxLens] = uint32_t(len);
    if (++pending_ >= batch_)
      flush();
    return PubResult::Ok;
  }

  // Sends what is pending: one corked write per reader.
  void flush() {
    if (!pending_)
      return;
    for (WS *ws : clients_)
      ws->cork([&] {
        for (uint32_t i = 0; i < pending_; ++i)
          ws->send(std::string_view(reinterpret_cast<const char *>(staging_.data()) +
                                        size_t(i) * msg_size_,
                                    lens_[i % kMaxLens]),
                   uWS::OpCode::BINARY);
      });
    pending_ = 0;
  }

  void close() {
    if (listen_) {
      us_listen_socket_close(0, listen_);
      listen_ = nullptr;
    }
    for (WS *ws : std::vector<WS *>(clients_))
      ws->end(1000);
    for (int i = 0; i < 100; ++i)
      pump();
  }

private:
  static constexpr uint32_t kMaxLens = 4096;
  us_loop_t *loop_ = nullptr;
  std::unique_ptr<uWS::App> app_;
  us_listen_socket_t *listen_ = nullptr;
  std::vector<WS *> clients_;
  std::vector<uint8_t> staging_;
  uint32_t lens_[kMaxLens] = {};
  size_t msg_size_ = 0, max_bp_ = 0;
  uint32_t batch_ = 1, pending_ = 0;
};

class Subscriber {
public:
  Subscriber() = default;
  Subscriber(const Subscriber &) = delete;
  Subscriber &operator=(const Subscriber &) = delete;
  ~Subscriber() {
    if (fd_ >= 0)
      ::close(fd_);
  }

  void init(const std::string &host, int port, size_t msg_size) {
    buf_.resize(std::max<size_t>(4 << 20, 4 * (msg_size + 16)));
    fd_ = ::socket(AF_INET, SOCK_STREAM, 0);
    if (fd_ < 0)
      throw std::runtime_error("socket failed");
    int one = 1;
    setsockopt(fd_, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    sockaddr_in a{};
    a.sin_family = AF_INET;
    a.sin_port = htons(uint16_t(port));
    if (inet_pton(AF_INET, host.c_str(), &a.sin_addr) != 1)
      throw std::runtime_error("bad host " + host);
    if (::connect(fd_, reinterpret_cast<sockaddr *>(&a), sizeof(a)) != 0)
      throw std::runtime_error("connect " + host + ":" + std::to_string(port) + ": " +
                               std::strerror(errno));
    const std::string req = "GET / HTTP/1.1\r\nHost: " + host + ":" + std::to_string(port) +
                            "\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                            "Sec-WebSocket-Version: 13\r\n\r\n";
    if (::send(fd_, req.data(), req.size(), 0) != ssize_t(req.size()))
      throw std::runtime_error("handshake send failed");
    // Read the HTTP response; anything after the blank line is frame data.
    std::string resp;
    char tmp[4096];
    size_t end = std::string::npos;
    while (end == std::string::npos) {
      const ssize_t n = ::recv(fd_, tmp, sizeof(tmp), 0);
      if (n <= 0)
        throw std::runtime_error("handshake: connection closed");
      resp.append(tmp, size_t(n));
      end = resp.find("\r\n\r\n");
    }
    if (resp.rfind("HTTP/1.1 101", 0) != 0)
      throw std::runtime_error("handshake refused: " + resp.substr(0, resp.find('\r')));
    const size_t extra = resp.size() - (end + 4);
    std::memcpy(buf_.data(), resp.data() + end + 4, extra);
    tail_ = extra;
    fcntl(fd_, F_SETFL, fcntl(fd_, F_GETFL) | O_NONBLOCK);
  }

  bool closed() const { return closed_; }

  // Calls handler(const uint8_t* msg, size_t len) for each whole binary frame.
  template <class Handler> int poll(Handler &handler, int limit) {
    if (tail_ < buf_.size()) {
      const ssize_t n = ::recv(fd_, buf_.data() + tail_, buf_.size() - tail_, MSG_DONTWAIT);
      if (n > 0)
        tail_ += size_t(n);
      else if (n == 0)
        closed_ = true;
    }
    int count = 0;
    while (count < limit) {
      const size_t avail = tail_ - head_;
      if (avail < 2)
        break;
      const uint8_t *p = buf_.data() + head_;
      const uint8_t opcode = p[0] & 0x0f;
      uint64_t len = p[1] & 0x7f;
      size_t hdr = 2;
      if (len == 126) {
        if (avail < 4)
          break;
        len = (uint64_t(p[2]) << 8) | p[3];
        hdr = 4;
      } else if (len == 127) {
        if (avail < 10)
          break;
        len = 0;
        for (int i = 0; i < 8; ++i)
          len = (len << 8) | p[2 + i];
        hdr = 10;
      }
      if (p[1] & 0x80)
        hdr += 4; // masked (servers do not mask; tolerate it anyway)
      if (avail < hdr + len)
        break;
      if (opcode == 0x2 || opcode == 0x0)
        handler(p + hdr, size_t(len));
      else if (opcode == 0x8)
        closed_ = true;
      head_ += hdr + size_t(len);
      ++count;
    }
    if (head_ == tail_) {
      head_ = tail_ = 0;
    } else if (head_ > buf_.size() / 2) {
      std::memmove(buf_.data(), buf_.data() + head_, tail_ - head_);
      tail_ -= head_;
      head_ = 0;
    }
    return count;
  }

private:
  int fd_ = -1;
  std::vector<uint8_t> buf_;
  size_t head_ = 0, tail_ = 0;
  bool closed_ = false;
};

} // namespace c3::uws
