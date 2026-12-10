// c3_worker: one writer or one reader of the M x N scenario, on any medium.
//
// Protocol with the node agent (stdin / stdout, one line each):
//   worker -> agent  READY {json}        set up, connected, waiting
//   agent  -> worker START <realtime_ns> <warmup_ns> <measure_ns>
//   worker -> agent  DONE ok | DONE error <message>
//
// Output files in --out:
//   <role><id>.timeseries.csv   one row per stream per interval
//   <role><id>-s<stream>.hist.csv  measure-phase latency histogram (readers)
//   <role><id>.summary.json
#include "common/affinity.hpp"
#include "common/clock.hpp"
#include "common/histogram.hpp"
#include "common/perf_counters.hpp"
#include "media/aeron_media.hpp"
#include "media/message.hpp"
#include "media/shm_ring.hpp"
#include "media/uws_media.hpp"

#include <cstdio>
#include <iostream>
#include <map>
#include <memory>
#include <optional>
#include <sstream>
#include <string>
#include <thread>
#include <atomic>
#include <unistd.h>
#include <vector>

#ifndef C3_GIT_COMMIT
#define C3_GIT_COMMIT "unknown"
#endif

namespace c3 {
namespace {

struct Args {
  std::map<std::string, std::string> kv;

  static Args parse(int argc, char **argv) {
    Args a;
    for (int i = 1; i < argc; ++i) {
      std::string k = argv[i];
      if (k.rfind("--", 0) != 0)
        throw std::runtime_error("unexpected argument: " + k);
      k = k.substr(2);
      if (i + 1 < argc && std::string(argv[i + 1]).rfind("--", 0) != 0)
        a.kv[k] = argv[++i];
      else
        a.kv[k] = "1";
    }
    return a;
  }
  bool has(const std::string &k) const { return kv.count(k) != 0; }
  std::string str(const std::string &k, std::optional<std::string> def = {}) const {
    auto it = kv.find(k);
    if (it != kv.end())
      return it->second;
    if (def)
      return *def;
    throw std::runtime_error("missing --" + k);
  }
  long long num(const std::string &k, std::optional<long long> def = {}) const {
    auto it = kv.find(k);
    if (it != kv.end())
      return std::stoll(it->second);
    if (def)
      return *def;
    throw std::runtime_error("missing --" + k);
  }
};

std::vector<int> parse_list(const std::string &s) {
  std::vector<int> out;
  std::stringstream ss(s);
  std::string item;
  while (std::getline(ss, item, ','))
    if (!item.empty())
      out.push_back(std::stoi(item));
  return out;
}

std::string json_escape(const std::string &s) {
  std::string o;
  for (char c : s) {
    if (c == '"' || c == '\\')
      o += '\\';
    if (c == '\n') {
      o += "\\n";
      continue;
    }
    o += c;
  }
  return o;
}

std::string build_info_json() {
  std::ostringstream o;
  o << "{\"compiler\":\"" << json_escape(__VERSION__) << "\",\"git_commit\":\""
    << C3_GIT_COMMIT << "\",\"aeron_version\":\"" << aeron_version_full()
    << "\",\"cxx_flags\":\"" << json_escape(C3_CXX_FLAGS) << "\"}";
  return o.str();
}

std::string hostname() {
  char buf[256] = {};
  gethostname(buf, sizeof(buf) - 1);
  return buf;
}

// Collects per-interval rows in memory; written out after the run so no I/O
// happens on the hot path.
struct Row {
  uint64_t t_ns;
  const char *phase;
  int stream;
  uint64_t msgs, bytes;
  uint64_t p50, p90, p99, p999, max;
  bool has_lat;
  uint64_t backpressure, lost, corrupt;
  PerfCounters::Sample perf;
  bool has_perf;
};

struct StreamStats {
  int stream = 0;
  uint64_t expected_seq = 0;
  bool ended = false;
  uint64_t msgs = 0, bytes = 0, lost = 0, corrupt = 0, backpressure = 0;
  Histogram interval_hist;
  Histogram run_hist;
  // Totals over the measure phase only.
  uint64_t m_msgs = 0, m_bytes = 0, m_lost = 0, m_corrupt = 0, m_backpressure = 0;
};

class Worker {
public:
  explicit Worker(const Args &a) : a_(a), clock_(1.0) {}

  int run() {
    role_ = a_.str("role");
    id_ = int(a_.num("id"));
    cpu_ = int(a_.num("cpu"));
    medium_ = a_.str("medium");
    run_id_ = a_.str("run-id");
    out_ = a_.str("out");
    msg_size_ = size_t(a_.num("msg-size"));
    rate_ = uint64_t(a_.num("rate", 0));
    interval_ns_ = uint64_t(a_.num("interval-ms", 100)) * 1'000'000ull;
    drain_ns_ = uint64_t(a_.num("drain-timeout-ms", 3000)) * 1'000'000ull;
    perf_mode_ = a_.str("perf", "off");
    read_copy_ = a_.str("read-mode", "checksum") == "copy";
    if (msg_size_ < kMinMsgSize)
      throw std::runtime_error("msg-size must be >= 32");

    pin_to_cpu(cpu_);
    clock_ = TscClock(calibrate_tsc_hz());
    setup_medium();
    if (perf_mode_ == "counters")
      perf_opened_ = perf_.open();

    std::cout << "READY {\"tsc_hz\":" << uint64_t(clock_.hz())
              << ",\"perf_counters\":" << perf_opened_ << "}" << std::endl;

    uint64_t start_rt = 0, warmup_ns = 0, measure_ns = 0;
    wait_for_start(start_rt, warmup_ns, measure_ns);
    tsc0_ = rdtsc();
    warm_end_ = tsc0_ + clock_.from_ns(warmup_ns);
    meas_end_ = warm_end_ + clock_.from_ns(measure_ns);
    interval_ticks_ = clock_.from_ns(interval_ns_);
    if (perf_opened_)
      perf_.start();
    last_perf_ = perf_.read();

    if (role_ == "writer")
      run_writer();
    else
      run_reader();

    write_outputs(warmup_ns, measure_ns);
    std::cout << "DONE ok" << std::endl;
    return 0;
  }

private:
  // Reads START from the agent and waits for the start time. A uws writer must
  // keep its event loop turning meanwhile (readers connect and handshake now).
  void wait_for_start(uint64_t &start_rt, uint64_t &warmup_ns, uint64_t &measure_ns) {
    std::atomic<int> got{0};
    std::string cmd;
    auto read_start = [&] {
      if (!(std::cin >> cmd >> start_rt >> warmup_ns >> measure_ns) || cmd != "START")
        got.store(-1);
      else
        got.store(1);
    };
    if (uws_pub_) {
      std::thread t(read_start);
      while (got.load() == 0) {
        uws_pub_->pump();
        usleep(200);
      }
      t.join();
    } else {
      read_start();
    }
    if (got.load() != 1)
      throw std::runtime_error("expected START <rt_ns> <warmup_ns> <measure_ns>");
    // Sleep until 2 ms before the start (pumping a uws loop), then spin.
    for (;;) {
      const uint64_t now = realtime_ns();
      if (now >= start_rt)
        break;
      if (uws_pub_)
        uws_pub_->pump();
      else if (start_rt - now > 2'000'000)
        usleep(useconds_t((start_rt - now - 2'000'000) / 1000));
    }
  }

  bool is_shm() const { return medium_ == "shm"; }
  bool is_uws() const { return medium_ == "uws"; }
  int ws_port(int writer) const { return int(a_.num("ws-port-base", 41100)) + writer; }
  std::string ws_host() const { return a_.str("ws-host", "127.0.0.1"); }
  bool is_aeron() const { return medium_ == "aeron_ipc" || medium_ == "aeron_udp"; }

  std::string aeron_channel(int writer) const {
    if (medium_ == "aeron_ipc")
      return aeron::ipc_channel();
    return aeron::udp_channel(a_.str("udp-host", "127.0.0.1"),
                              int(a_.num("udp-port-base", 40100)) + writer);
  }
  static int32_t stream_id(int writer) { return 1000 + writer; }

  void setup_medium() {
    if (is_aeron())
      aeron_client_.init(a_.str("aeron-dir"));
    else if (!is_shm() && !is_uws())
      throw std::runtime_error("unknown medium: " + medium_);

    if (role_ == "writer") {
      StreamStats s;
      s.stream = id_;
      streams_.push_back(s);
      if (is_shm()) {
        shm_pub_ = std::make_unique<shm::Publisher>();
        shm::Config c;
        c.msg_size = msg_size_;
        c.slot_count = uint64_t(a_.num("ring-slots", 4096));
        c.slot_align = uint64_t(a_.num("slot-align", 64));
        c.policy = shm::parse_policy(a_.str("policy", "block"));
        c.commit = shm::parse_commit(a_.str("commit", "slot"));
        c.batch = uint32_t(a_.num("batch", 1));
        shm_pub_->init(shm::segment_name(run_id_, id_), c);
      } else if (is_uws()) {
        uws_pub_ = std::make_unique<uws::Publisher>();
        uws_pub_->init(ws_host(), ws_port(id_), msg_size_, uint32_t(a_.num("batch", 1)),
                       size_t(a_.num("ws-max-backpressure", 4 << 20)));
      } else {
        aeron_pub_ = std::make_unique<aeron::Publisher>();
        aeron_pub_->init(aeron_client_, aeron_channel(id_), stream_id(id_), msg_size_);
      }
      return;
    }

    if (role_ != "reader")
      throw std::runtime_error("role must be writer or reader");
    const auto writers = parse_list(a_.str("streams"));
    if (writers.empty())
      throw std::runtime_error("reader needs --streams");
    for (int w : writers) {
      StreamStats s;
      s.stream = w;
      streams_.push_back(s);
      if (is_shm()) {
        auto sub = std::make_unique<shm::Subscriber>();
        sub->init(shm::segment_name(run_id_, w), id_);
        shm_subs_.push_back(std::move(sub));
      } else if (is_uws()) {
        auto sub = std::make_unique<uws::Subscriber>();
        sub->init(ws_host(), ws_port(w), msg_size_);
        uws_subs_.push_back(std::move(sub));
      } else {
        auto sub = std::make_unique<aeron::Subscriber>();
        const bool fragmented = msg_size_ > size_t(a_.num("aeron-max-payload", 1376));
        sub->init(aeron_client_, aeron_channel(w), stream_id(w), fragmented);
        aeron_subs_.push_back(std::move(sub));
      }
    }
    // Aeron readers are only READY once every subscribed stream has an image.
    if (is_aeron()) {
      const uint64_t deadline = monotonic_ns() + 10'000'000'000ull;
      for (;;) {
        aeron_client_.do_work();
        bool all = true;
        for (auto &s : aeron_subs_)
          all = all && s->image_count() > 0;
        if (all)
          break;
        if (monotonic_ns() > deadline)
          throw std::runtime_error("timed out waiting for Aeron images");
        usleep(1000);
      }
    }
  }

  const char *phase_at(uint64_t tsc) const {
    if (tsc <= warm_end_)
      return "warmup";
    if (tsc <= meas_end_)
      return "measure";
    return "drain";
  }

  void flush_interval(uint64_t interval_end_tsc) {
    const char *phase = phase_at(interval_end_tsc);
    const bool measure = phase[0] == 'm';
    PerfCounters::Sample now_perf{};
    if (perf_opened_)
      now_perf = perf_.read();
    bool first = true;
    for (auto &s : streams_) {
      Row r{};
      r.t_ns = clock_.to_ns(interval_end_tsc - tsc0_);
      r.phase = phase;
      r.stream = s.stream;
      r.msgs = s.msgs;
      r.bytes = s.bytes;
      r.backpressure = s.backpressure;
      r.lost = s.lost;
      r.corrupt = s.corrupt;
      const Histogram &h = s.interval_hist;
      r.has_lat = role_ == "reader" && h.count() > 0;
      if (r.has_lat) {
        r.p50 = h.percentile(0.5);
        r.p90 = h.percentile(0.9);
        r.p99 = h.percentile(0.99);
        r.p999 = h.percentile(0.999);
        r.max = h.max();
      }
      if (first && perf_opened_) {
        r.has_perf = true;
        for (int i = 0; i < PerfCounters::kCount; ++i) {
          r.perf.ok[i] = now_perf.ok[i];
          r.perf.v[i] = now_perf.v[i] - last_perf_.v[i];
        }
      }
      first = false;
      rows_.push_back(r);
      if (measure) {
        s.run_hist.merge(s.interval_hist);
        s.m_msgs += s.msgs;
        s.m_bytes += s.bytes;
        s.m_lost += s.lost;
        s.m_corrupt += s.corrupt;
        s.m_backpressure += s.backpressure;
      }
      s.interval_hist.reset();
      s.msgs = s.bytes = s.lost = s.corrupt = s.backpressure = 0;
    }
    if (perf_opened_)
      last_perf_ = now_perf;
  }

  template <class Fill> PubResult publish(Fill &&fill) {
    if (shm_pub_)
      return shm_pub_->publish(msg_size_, fill);
    if (uws_pub_)
      return uws_pub_->publish(msg_size_, fill);
    return aeron_pub_->publish(msg_size_, fill);
  }

  void flush() {
    if (shm_pub_)
      shm_pub_->flush();
    if (uws_pub_) {
      uws_pub_->flush();
      if (uws_pub_->max_buffered())
        uws_pub_->pump();
    }
  }

  void run_writer() {
    StreamStats &s = streams_[0];
    const uint64_t period = rate_ ? uint64_t(clock_.hz() / double(rate_)) : 0;
    uint64_t next_send = tsc0_;
    uint64_t next_tick = tsc0_ + interval_ticks_;
    uint64_t seq = 0;
    for (;;) {
      const uint64_t now = rdtsc();
      if (now >= next_tick) {
        flush_interval(next_tick);
        next_tick += interval_ticks_;
        if (is_aeron())
          aeron_client_.do_work();
      }
      if (now >= meas_end_) {
        flush();
        break;
      }
      uint64_t stamp = now;
      if (period) {
        if (now < next_send) {
          flush(); // nothing due: publish a partly filled batch now
          continue;
        }
        stamp = next_send; // intended send time: avoids coordinated omission
      }
      const PubResult r = publish([&](uint8_t *d) {
        fill_message(d, msg_size_, seq, stamp, uint32_t(id_), 0);
      });
      if (r == PubResult::Ok) {
        ++seq;
        ++s.msgs;
        s.bytes += msg_size_;
        if (period)
          next_send += period;
      } else if (r == PubResult::Error) {
        throw std::runtime_error("publish failed");
      } else {
        ++s.backpressure;
      }
    }
    // End of stream marker; readers stop once they have one from every writer.
    const uint64_t deadline = meas_end_ + clock_.from_ns(drain_ns_);
    for (;;) {
      const uint64_t now = rdtsc();
      if (now >= next_tick) {
        flush_interval(next_tick);
        next_tick += interval_ticks_;
        if (is_aeron())
          aeron_client_.do_work();
      }
      const PubResult r = publish([&](uint8_t *d) {
        fill_message(d, msg_size_, seq, now, uint32_t(id_), kFlagEnd);
      });
      if (r == PubResult::Ok) {
        flush();
        break;
      }
      if (now >= deadline) {
        end_sent_ = false;
        break;
      }
    }
    flush_interval(rdtsc());
    // Keep the publication alive briefly so Aeron readers can drain.
    if (is_aeron()) {
      const uint64_t linger = rdtsc() + clock_.from_ns(200'000'000);
      while (rdtsc() < linger)
        aeron_client_.do_work();
    }
    if (uws_pub_) { // drain what is still buffered for slow readers
      const uint64_t linger = rdtsc() + clock_.from_ns(drain_ns_);
      while (uws_pub_->max_buffered() && rdtsc() < linger)
        uws_pub_->pump();
      for (int i = 0; i < 1000; ++i)
        uws_pub_->pump();
    }
  }

  void on_message(StreamStats &s, const uint8_t *msg, size_t len) {
    const uint64_t now = rdtsc();
    const MsgHeader h = read_header(msg);
    if (h.flags & kFlagEnd) {
      s.ended = true;
      return;
    }
    s.interval_hist.record(now > h.stamp_tsc ? clock_.to_ns(now - h.stamp_tsc) : 0);
    if (h.seq > s.expected_seq)
      s.lost += h.seq - s.expected_seq;
    s.expected_seq = h.seq + 1;
    bool ok;
    if (read_copy_) {
      std::memcpy(copy_buf_.data(), msg, len);
      ok = verify_payload(copy_buf_.data(), len, h.seq);
    } else {
      ok = verify_payload(msg, len, h.seq);
    }
    if (!ok)
      ++s.corrupt;
    ++s.msgs;
    s.bytes += len;
  }

  void run_reader() {
    copy_buf_.resize(msg_size_ + 64);
    uint64_t next_tick = tsc0_ + interval_ticks_;
    const uint64_t deadline = meas_end_ + clock_.from_ns(drain_ns_);
    for (;;) {
      const uint64_t now = rdtsc();
      if (now >= next_tick) {
        flush_interval(next_tick);
        next_tick += interval_ticks_;
        if (is_aeron())
          aeron_client_.do_work();
      }
      bool all_ended = true;
      for (auto &s : streams_)
        all_ended = all_ended && s.ended;
      if (all_ended || now >= deadline)
        break;
      for (size_t i = 0; i < streams_.size(); ++i) {
        StreamStats &s = streams_[i];
        if (s.ended)
          continue;
        auto handler = [this, &s](const uint8_t *m, size_t l) { on_message(s, m, l); };
        if (is_shm())
          shm_subs_[i]->poll(handler, 64);
        else if (is_uws())
          uws_subs_[i]->poll(handler, 64);
        else
          aeron_subs_[i]->poll(handler, 64);
      }
    }
    flush_interval(rdtsc());
    for (auto &s : streams_)
      if (!s.ended)
        timed_out_streams_.push_back(s.stream);
  }

  std::string prefix() const { return out_ + "/" + role_ + std::to_string(id_); }

  void write_outputs(uint64_t warmup_ns, uint64_t measure_ns) {
    const std::string host = hostname();
    if (std::FILE *f = std::fopen((prefix() + ".timeseries.csv").c_str(), "w")) {
      std::fprintf(f, "run_id,t_ns,phase,host,cpu,role,id,medium,stream,msgs,bytes,"
                      "lat_p50,lat_p90,lat_p99,lat_p999,lat_max,backpressure,lost,"
                      "corrupt,cycles,instructions,llc_miss,dtlb_miss\n");
      for (const Row &r : rows_) {
        std::fprintf(f, "%s,%llu,%s,%s,%d,%s,%d,%s,%d,%llu,%llu,", run_id_.c_str(),
                     (unsigned long long)r.t_ns, r.phase, host.c_str(), cpu_,
                     role_.c_str(), id_, medium_.c_str(), r.stream,
                     (unsigned long long)r.msgs, (unsigned long long)r.bytes);
        if (r.has_lat)
          std::fprintf(f, "%llu,%llu,%llu,%llu,%llu,", (unsigned long long)r.p50,
                       (unsigned long long)r.p90, (unsigned long long)r.p99,
                       (unsigned long long)r.p999, (unsigned long long)r.max);
        else
          std::fprintf(f, ",,,,,");
        std::fprintf(f, "%llu,%llu,%llu", (unsigned long long)r.backpressure,
                     (unsigned long long)r.lost, (unsigned long long)r.corrupt);
        for (int i = 0; i < PerfCounters::kCount; ++i) {
          if (r.has_perf && r.perf.ok[i])
            std::fprintf(f, ",%llu", (unsigned long long)r.perf.v[i]);
          else
            std::fprintf(f, ",");
        }
        std::fprintf(f, "\n");
      }
      std::fclose(f);
    }

    std::ostringstream js;
    js << "{\"run_id\":\"" << run_id_ << "\",\"host\":\"" << host << "\",\"role\":\""
       << role_ << "\",\"id\":" << id_ << ",\"cpu\":" << cpu_
       << ",\"cpu_at_end\":" << current_cpu() << ",\"medium\":\"" << medium_
       << "\",\"msg_size\":" << msg_size_ << ",\"rate\":" << rate_
       << ",\"tsc_hz\":" << uint64_t(clock_.hz()) << ",\"warmup_ns\":" << warmup_ns
       << ",\"measure_ns\":" << measure_ns << ",\"perf_mode\":\"" << perf_mode_
       << "\",\"perf_counters_opened\":" << perf_opened_
       << ",\"end_sent\":" << (end_sent_ ? "true" : "false");
    if (aeron_pub_)
      js << ",\"aeron_max_payload\":" << aeron_pub_->max_payload()
         << ",\"aeron_term_length\":" << aeron_pub_->term_length();
    js << ",\"timed_out_streams\":[";
    for (size_t i = 0; i < timed_out_streams_.size(); ++i)
      js << (i ? "," : "") << timed_out_streams_[i];
    js << "],\"build\":" << build_info_json() << ",\"streams\":[";
    for (size_t i = 0; i < streams_.size(); ++i) {
      const StreamStats &s = streams_[i];
      const double secs = double(measure_ns) / 1e9;
      js << (i ? "," : "") << "{\"stream\":" << s.stream << ",\"msgs\":" << s.m_msgs
         << ",\"bytes\":" << s.m_bytes << ",\"msgs_per_s\":" << double(s.m_msgs) / secs
         << ",\"gb_per_s\":" << double(s.m_bytes) / secs / 1e9 << ",\"lost\":" << s.m_lost
         << ",\"corrupt\":" << s.m_corrupt << ",\"backpressure\":" << s.m_backpressure;
      if (role_ == "reader") {
        const Histogram &h = s.run_hist;
        js << ",\"lat_count\":" << h.count() << ",\"lat_min\":" << h.min()
           << ",\"lat_mean\":" << h.mean() << ",\"lat_p50\":" << h.percentile(0.5)
           << ",\"lat_p90\":" << h.percentile(0.9) << ",\"lat_p99\":" << h.percentile(0.99)
           << ",\"lat_p999\":" << h.percentile(0.999)
           << ",\"lat_p9999\":" << h.percentile(0.9999) << ",\"lat_max\":" << h.max();
        if (std::FILE *f = std::fopen(
                (prefix() + "-s" + std::to_string(s.stream) + ".hist.csv").c_str(), "w")) {
          h.write_csv(f);
          std::fclose(f);
        }
      }
      js << "}";
    }
    js << "]}\n";
    if (std::FILE *f = std::fopen((prefix() + ".summary.json").c_str(), "w")) {
      std::fputs(js.str().c_str(), f);
      std::fclose(f);
    }
  }

  const Args &a_;
  std::string role_, medium_, run_id_, out_, perf_mode_;
  int id_ = 0, cpu_ = -1;
  size_t msg_size_ = 0;
  uint64_t rate_ = 0, interval_ns_ = 0, drain_ns_ = 0;
  bool read_copy_ = false;
  bool end_sent_ = true;
  TscClock clock_;
  uint64_t tsc0_ = 0, warm_end_ = 0, meas_end_ = 0, interval_ticks_ = 0;

  aeron::Client aeron_client_;
  std::unique_ptr<shm::Publisher> shm_pub_;
  std::unique_ptr<aeron::Publisher> aeron_pub_;
  std::vector<std::unique_ptr<shm::Subscriber>> shm_subs_;
  std::vector<std::unique_ptr<aeron::Subscriber>> aeron_subs_;
  std::unique_ptr<uws::Publisher> uws_pub_;
  std::vector<std::unique_ptr<uws::Subscriber>> uws_subs_;

  std::vector<StreamStats> streams_;
  std::vector<Row> rows_;
  std::vector<int> timed_out_streams_;
  std::vector<uint8_t> copy_buf_;

  PerfCounters perf_;
  int perf_opened_ = 0;
  PerfCounters::Sample last_perf_{};
};

} // namespace
} // namespace c3

int main(int argc, char **argv) {
  try {
    const auto args = c3::Args::parse(argc, argv);
    if (args.has("version")) {
      std::cout << c3::build_info_json() << std::endl;
      return 0;
    }
    c3::Worker w(args);
    return w.run();
  } catch (const std::exception &e) {
    std::cout << "DONE error " << e.what() << std::endl;
    std::cerr << "c3_worker: " << e.what() << std::endl;
    return 1;
  }
}
