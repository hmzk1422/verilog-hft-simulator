#!/usr/bin/env python3
"""
benchmark_pipeline.py
=====================
Single-file benchmark that measures the real software path:

    binary quote packet stream (TCP loopback)
        -> C++ packet decode
        -> SystemVerilog spread_detector (Verilated RTL)
        -> bounded request ring (swappable: mmap SPSC ring or mutex ring)
        -> C++ z-score decision maker (strategy_core.h)
        -> decision response ring (swappable: SPSC ring or mutex ring)
        -> Verilated RTL decision acknowledgement

The inner core has three swappable parts (see LATENCY_BENCHMARK.md):

  --queue   spsc | mutex                 request/response queue implementation
  --cpu-mode baseline | affinity | isolated | tuned
                                         CPU pinning / isolation / tuning
  --wait    block | yield | spin         how the strategy thread waits for work

It reports:
  * isolated Verilator RTL evaluation time (ns)
  * packet received -> RTL output ready (us)
  * RTL output ready -> C++ strategy pop (us)
  * C++ strategy compute (z-score + risk) (us)
  * packet received -> RTL -> C++ decision latency (us)  [end-to-end]
  * packet received -> RTL acknowledgement latency (us)
  * Yosys generic synthesis cell counts (optional)
  * Xilinx Vivado post-synthesis utilization if an existing report is present

This is a software measurement on the host CPU. The Verilator evaluation time
is the host CPU time to execute the compiled RTL model, NOT an FPGA clock
period, and it is NOT a packet->RTL->C++ end-to-end number.

Requirements (Linux / WSL):
  verilator, g++ (C++20), make, python3.  yosys is optional (--no-yosys).
  The RTL source is hardware/rtl/spread_detector.sv; no project source files
  are modified. Build artefacts live in a temporary directory.

Usage (from the repository root, inside WSL/Linux):
  python3 benchmark_pipeline.py
  python3 benchmark_pipeline.py --samples 20000 --pace-us 200 --rtl-iters 200000
  python3 benchmark_pipeline.py --queue mutex --wait yield --cpu-mode baseline
  python3 benchmark_pipeline.py --matrix --log-dir benchmark_output/matrix
  python3 benchmark_pipeline.py --no-yosys --keep-build
  python3 benchmark_pipeline.py --log benchmark_output/latency_run.txt

The --log option also writes the full stdout of the run to that file, so the
numbers quoted in LATENCY_BENCHMARK.md can be traced to a raw run log.
"""

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


class Tee:
    """Write to the console and to a log file at the same time."""

    def __init__(self, stream, log_path: Path):
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._stream = stream
        self._file = log_path.open('w', encoding='utf-8', newline='\n')

    def write(self, text):
        self._stream.write(text)
        self._file.write(text)
        return len(text)

    def flush(self):
        self._stream.flush()
        self._file.flush()

    def close(self):
        self._file.close()


CPP_HARNESS = r'''
#include "Vspread_detector.h"
#include "verilated.h"
#include "mmap_spsc_ring.h"
#include "spsc_ring.h"
#include "strategy_core.h"

#include <arpa/inet.h>
#include <dirent.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/resource.h>
#include <unistd.h>

#if defined(__linux__)
#include <pthread.h>
#include <sched.h>
#endif

#include <algorithm>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iostream>
#include <mutex>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <type_traits>
#include <vector>

namespace {

using Clock = std::chrono::steady_clock;

inline int64_t now_ns() {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(
               Clock::now().time_since_epoch())
        .count();
}

// Cheap spin hint: keeps the core hot without burning full power.
inline void cpu_relax() {
#if defined(__x86_64__) || defined(__i386__)
    __builtin_ia32_pause();
#else
    std::this_thread::yield();
#endif
}

// Pin the calling thread to one CPU. Returns false if pinning is unavailable.
inline bool pin_current_thread(int cpu) {
#if defined(__linux__)
    if (cpu < 0) return false;
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(cpu, &set);
    return ::pthread_setaffinity_np(::pthread_self(), sizeof(set), &set) == 0;
#else
    (void)cpu;
    return false;
#endif
}

// Why a tuning step did not apply. Empty when it applied.
std::string g_rt_note;
std::string g_mlock_note;
std::string g_irq_note;
int g_irqs_moved = 0;

// Best-effort real-time priority for the calling thread.
inline bool enable_realtime(int priority) {
#if defined(__linux__)
    struct rlimit rl{99, 99};
    ::setrlimit(RLIMIT_RTPRIO, &rl);
    sched_param sp{};
    sp.sched_priority = priority;
    const int rc = ::pthread_setschedparam(::pthread_self(), SCHED_FIFO, &sp);
    if (rc != 0) {
        g_rt_note = std::string("SCHED_FIFO: ") + std::strerror(rc);
        return false;
    }
    return true;
#else
    (void)priority;
    g_rt_note = "not Linux";
    return false;
#endif
}

inline bool enable_mlockall() {
#if defined(__linux__)
    struct rlimit rl{RLIM_INFINITY, RLIM_INFINITY};
    ::setrlimit(RLIMIT_MEMLOCK, &rl);
    if (::mlockall(MCL_CURRENT | MCL_FUTURE) == 0) return true;
    g_mlock_note = std::string("mlockall: ") + std::strerror(errno);
    return false;
#else
    g_mlock_note = "not Linux";
    return false;
#endif
}

#pragma pack(push, 1)
struct QuotePacket {
    std::uint16_t symbol_id;
    std::uint16_t bybit_fee_bps;
    std::uint16_t binance_fee_bps;
    std::uint16_t reserved;
    std::uint32_t bybit_bid;
    std::uint32_t bybit_ask;
    std::uint32_t binance_bid;
    std::uint32_t binance_ask;
    std::uint64_t min_profit;
    std::uint32_t transaction_id;
};
#pragma pack(pop)

struct Decision {
    std::uint16_t symbol_index;
    std::uint32_t transaction_id;
    std::uint8_t candidate;
    std::uint8_t direction;
    std::uint32_t bybit_bid;
    std::uint32_t bybit_ask;
    std::uint32_t binance_bid;
    std::uint32_t binance_ask;
    std::uint16_t bybit_fee_bps;
    std::uint16_t binance_fee_bps;
    std::int64_t net_profit_raw;
    std::int64_t received_ns;
};

struct DecisionResponse {
    std::uint32_t transaction_id;
    std::uint8_t execute;
    std::uint32_t quantity;
    std::int64_t pop_ns;       // strategy thread popped the RTL request
    std::int64_t decision_ns;  // strategy thread finished z-score + risk check
};

static_assert(std::is_trivially_copyable_v<Decision>);
static_assert(std::is_trivially_copyable_v<DecisionResponse>);

constexpr std::size_t kQueueCapacity = 4096;

// ---------------------------------------------------------------------------
// Swappable part 1: the request/response queue.
//
// MmapSpscRing (exchange/mmap_spsc_ring.h) and SpscRing (exchange/spsc_ring.h)
// are lock-free single-producer/single-consumer rings. MutexRing is the
// baseline: one mutex around a fixed array, and a condition variable for the
// blocking wait. It exposes the same methods so the harness can swap it in.
// ---------------------------------------------------------------------------
template <typename T, std::size_t Capacity>
class MutexRing {
    static_assert(Capacity > 1);

public:
    bool try_push(const T& value) {
        {
            std::lock_guard<std::mutex> lock(mutex_);
            if (count_ == Capacity) return false;
            slots_[(head_ + count_) % Capacity] = value;
            ++count_;
        }
        {
            std::lock_guard<std::mutex> lock(wait_mutex_);
            ++sequence_;
        }
        cv_.notify_one();
        return true;
    }

    bool try_pop(T& value) {
        std::lock_guard<std::mutex> lock(mutex_);
        if (count_ == 0) return false;
        value = slots_[head_];
        head_ = (head_ + 1) % Capacity;
        --count_;
        return true;
    }

    std::size_t wake_sequence() const {
        std::lock_guard<std::mutex> lock(wait_mutex_);
        return sequence_;
    }

    void wait_for_data(std::size_t observed) {
        std::unique_lock<std::mutex> lock(wait_mutex_);
        cv_.wait(lock, [&] { return sequence_ != observed; });
    }

    void wake() {
        {
            std::lock_guard<std::mutex> lock(wait_mutex_);
            ++sequence_;
        }
        cv_.notify_all();
    }

private:
    mutable std::mutex mutex_;
    T slots_[Capacity]{};
    std::size_t head_ = 0;
    std::size_t count_ = 0;
    mutable std::mutex wait_mutex_;
    std::condition_variable cv_;
    std::size_t sequence_ = 0;
};

// ---------------------------------------------------------------------------
// Swappable part 2: CPU placement / tuning.
// ---------------------------------------------------------------------------
struct CpuPolicy {
    bool pin = false;
    bool irq_isolation = false;
    bool realtime = false;
    bool mlock = false;
    std::vector<int> cores;
};

struct IrqRecord {
    std::string path;
    std::string original;
};

std::vector<int> parse_cpu_list(const std::string& text) {
    std::vector<int> out;
    std::stringstream ss(text);
    std::string part;
    while (std::getline(ss, part, ',')) {
        const auto dash = part.find('-');
        try {
            if (dash == std::string::npos) {
                if (!part.empty()) out.push_back(std::stoi(part));
            } else {
                const int lo = std::stoi(part.substr(0, dash));
                const int hi = std::stoi(part.substr(dash + 1));
                for (int c = lo; c <= hi; ++c) out.push_back(c);
            }
        } catch (...) {
            // A malformed field is ignored.
        }
    }
    std::sort(out.begin(), out.end());
    out.erase(std::unique(out.begin(), out.end()), out.end());
    return out;
}

std::string format_cpu_list(const std::vector<int>& cpus) {
    std::string out;
    for (std::size_t i = 0; i < cpus.size(); ++i) {
        if (i) out += ',';
        out += std::to_string(cpus[i]);
    }
    return out;
}

std::string read_text_file(const std::string& path) {
    std::ifstream in(path);
    if (!in) return std::string();
    std::stringstream ss;
    ss << in.rdbuf();
    std::string text = ss.str();
    while (!text.empty() && (text.back() == '\n' || text.back() == '\r'))
        text.pop_back();
    return text;
}

bool intersects(const std::vector<int>& a, const std::vector<int>& b) {
    for (int x : a)
        for (int y : b)
            if (x == y) return true;
    return false;
}

std::vector<int> online_cpus() {
    const auto list = parse_cpu_list(
        read_text_file("/sys/devices/system/cpu/online"));
    if (!list.empty()) return list;
    const long n = ::sysconf(_SC_NPROCESSORS_ONLN);
    std::vector<int> all;
    for (long c = 0; c < (n > 0 ? n : 0); ++c) all.push_back(static_cast<int>(c));
    return all;
}

std::string kernel_isolated_cpus() {
    return read_text_file("/sys/devices/system/cpu/isolated");
}

// Count IRQs that are allowed to run on any of the pinned CPUs.
int count_irqs_on_cores(const std::vector<int>& cores) {
    int count = 0;
    DIR* dir = ::opendir("/proc/irq");
    if (!dir) return -1;
    while (dirent* entry = ::readdir(dir)) {
        if (entry->d_name[0] == '.') continue;
        const std::string text = read_text_file(
            std::string("/proc/irq/") + entry->d_name + "/smp_affinity_list");
        if (text.empty()) continue;
        if (intersects(parse_cpu_list(text), cores)) ++count;
    }
    ::closedir(dir);
    return count;
}

// Move IRQs off the pinned CPUs (needs root). Returns the records to restore.
std::vector<IrqRecord> move_irqs_off_cores(const std::vector<int>& cores,
                                           int& moved) {
    std::vector<IrqRecord> saved;
    moved = 0;
    std::vector<int> others;
    for (int cpu : online_cpus()) {
        if (std::find(cores.begin(), cores.end(), cpu) == cores.end())
            others.push_back(cpu);
    }
    if (others.empty()) return saved;
    const std::string target = format_cpu_list(others);
    DIR* dir = ::opendir("/proc/irq");
    if (!dir) return saved;
    while (dirent* entry = ::readdir(dir)) {
        if (entry->d_name[0] == '.') continue;
        const std::string path = std::string("/proc/irq/") + entry->d_name +
                                 "/smp_affinity_list";
        const std::string text = read_text_file(path);
        if (text.empty()) continue;
        if (!intersects(parse_cpu_list(text), cores)) continue;
        errno = 0;
        std::ofstream out(path);
        if (out) out << target << "\n";
        if (out && out.good()) {
            saved.push_back(IrqRecord{path, text});
            ++moved;
        } else if (g_irq_note.empty()) {
            g_irq_note = "smp_affinity_list: " +
                         std::string(std::strerror(errno ? errno : EACCES));
        }
    }
    ::closedir(dir);
    return saved;
}

void restore_irqs(const std::vector<IrqRecord>& saved) {
    for (const auto& rec : saved) {
        std::ofstream out(rec.path);
        if (out) out << rec.original << "\n";
    }
}

struct IrqGuard {
    std::vector<IrqRecord> saved;
    ~IrqGuard() { restore_irqs(saved); }
    bool restore_all() {
        restore_irqs(saved);
        for (const auto& rec : saved) {
            const std::string now = read_text_file(rec.path);
            if (now != rec.original) return false;
        }
        return true;
    }
};

// ---------------------------------------------------------------------------
// Swappable part 3: how the strategy thread waits for the next record.
// ---------------------------------------------------------------------------
constexpr int kBlock = 0;  // sleep on atomic::wait / condition variable
constexpr int kYield = 1;  // call sched_yield() in a poll loop
constexpr int kSpin = 2;   // never yield; cpu_relax() in a poll loop

struct Summary {
    double mean = 0.0;
    double p50 = 0.0;
    double p95 = 0.0;
    double p99 = 0.0;
    double max = 0.0;
};

Summary summarize(std::vector<std::int64_t> values) {
    Summary s;
    if (values.empty()) return s;
    std::sort(values.begin(), values.end());
    double sum = 0.0;
    for (auto v : values) sum += static_cast<double>(v);
    s.mean = sum / static_cast<double>(values.size());
    auto pct = [&](double p) {
        std::size_t idx = static_cast<std::size_t>(
            std::ceil(p * static_cast<double>(values.size() - 1)));
        return static_cast<double>(values[idx]);
    };
    s.p50 = pct(0.50);
    s.p95 = pct(0.95);
    s.p99 = pct(0.99);
    s.max = static_cast<double>(values.back());
    return s;
}

QuotePacket make_packet(std::uint32_t i) {
    QuotePacket p{};
    p.symbol_id = 1;
    p.bybit_fee_bps = 0;
    p.binance_fee_bps = 0;
    p.reserved = 0;
    const std::uint32_t base = 1000000U;  // 100.0000 in price * 1e4 units
    const std::uint32_t phase = (i / 500U) % 3U;
    std::uint32_t edge;
    if (phase == 0U) edge = 3000U;
    else if (phase == 1U) edge = 1000U;
    else edge = 500U;
    p.bybit_bid = base;
    p.bybit_ask = base + 100U;
    if (phase == 2U) {
        p.binance_bid = base - edge;
        p.binance_ask = base - edge + 100U;
    } else {
        p.binance_bid = base + edge;
        p.binance_ask = base + edge + 100U;
    }
    p.min_profit = 0;
    p.transaction_id = i + 1U;
    return p;
}

bool recv_all(int fd, void* buffer, std::size_t bytes) {
    auto* out = static_cast<char*>(buffer);
    std::size_t got = 0;
    while (got < bytes) {
        const ssize_t n = ::recv(fd, out + got, bytes - got, 0);
        if (n <= 0) return false;
        got += static_cast<std::size_t>(n);
    }
    return true;
}

bool send_all(int fd, const void* buffer, std::size_t bytes) {
    const auto* data = static_cast<const char*>(buffer);
    std::size_t sent = 0;
    while (sent < bytes) {
        const ssize_t n = ::send(fd, data + sent, bytes - sent, 0);
        if (n <= 0) return false;
        sent += static_cast<std::size_t>(n);
    }
    return true;
}

std::int64_t signed_net_profit(const Vspread_detector& dut) {
    constexpr std::uint64_t mask = (std::uint64_t{1} << 49) - 1;
    const std::uint64_t raw = static_cast<std::uint64_t>(dut.net_profit_o) & mask;
    return static_cast<std::int64_t>(
        (raw ^ (std::uint64_t{1} << 48)) - (std::uint64_t{1} << 48));
}

// Drive one input through the Verilated RTL the same way source_main.cpp does:
// two rising edges (capture, then publish the registered output).
void rtl_feed(Vspread_detector& dut, const QuotePacket& p) {
    dut.clk = 0;
    dut.input_valid = 1;
    dut.quotes_valid = 1;
    dut.bybit_bid_i = p.bybit_bid;
    dut.bybit_ask_i = p.bybit_ask;
    dut.binance_bid_i = p.binance_bid;
    dut.binance_ask_i = p.binance_ask;
    dut.bybit_fee_bps_i = p.bybit_fee_bps;
    dut.binance_fee_bps_i = p.binance_fee_bps;
    dut.min_profit_i = p.min_profit;
    dut.symbol_id_i = p.symbol_id;
    dut.transaction_id_i = p.transaction_id;
    dut.eval();
    dut.clk = 1;
    dut.eval();
    dut.clk = 0;
    dut.input_valid = 0;
    dut.eval();
    dut.clk = 1;
    dut.eval();
}

void rtl_ack(Vspread_detector& dut, const DecisionResponse& r) {
    dut.clk = 0;
    dut.decision_valid_i = 1;
    dut.decision_execute_i = r.execute ? 1 : 0;
    dut.decision_quantity_i = r.quantity;
    dut.decision_transaction_id_i = r.transaction_id;
    dut.eval();
    dut.clk = 1;
    dut.eval();
    if (!dut.decision_ack_valid_o ||
        dut.decision_transaction_id_o != r.transaction_id ||
        static_cast<bool>(dut.decision_executed_o) != (r.execute != 0)) {
        throw std::runtime_error("RTL decision acknowledgement mismatch");
    }
    dut.clk = 0;
    dut.decision_valid_i = 0;
    dut.eval();
}

struct Options {
    int samples = 20000;
    int pace_us = 200;
    int rtl_iters = 200000;
    std::string queue = "spsc";
    std::string wait = "block";
    std::string cpu = "affinity";
    std::vector<int> cores{2, 3, 4};
    bool irq_isolation = false;
    bool irq_isolation_set = false;
    bool rt_priority = false;
};

Options parse_options(int argc, char** argv) {
    Options o;
    for (int i = 1; i < argc; ++i) {
        const std::string arg = argv[i];
        const auto eq = arg.find('=');
        if (eq == std::string::npos) continue;
        const std::string key = arg.substr(0, eq);
        const std::string value = arg.substr(eq + 1);
        if (key == "samples") o.samples = std::stoi(value);
        else if (key == "pace_us") o.pace_us = std::stoi(value);
        else if (key == "rtl_iters") o.rtl_iters = std::stoi(value);
        else if (key == "queue") o.queue = value;
        else if (key == "wait") o.wait = value;
        else if (key == "cpu") o.cpu = value;
        else if (key == "cores") o.cores = parse_cpu_list(value);
        else if (key == "irq_isolation") {
            o.irq_isolation_set = true;
            o.irq_isolation = value != "0";
        } else if (key == "rt_priority") {
            o.rt_priority = value != "0";
        }
    }
    return o;
}

CpuPolicy make_policy(const Options& o) {
    CpuPolicy p;
    p.cores = o.cores;
    if (o.cpu == "baseline") {
        // Nothing: default scheduler placement, default priorities.
    } else if (o.cpu == "affinity") {
        p.pin = true;
    } else if (o.cpu == "isolated") {
        p.pin = true;
        p.irq_isolation = true;
    } else if (o.cpu == "tuned") {
        p.pin = true;
        p.irq_isolation = true;
        p.mlock = true;
    } else {
        throw std::runtime_error("unknown cpu mode: " + o.cpu);
    }
    if (o.irq_isolation_set) p.irq_isolation = o.irq_isolation;
    // Real-time priority is opt-in: it is not part of the tuned definition and
    // it can starve the host when the threads never sleep.
    if (o.rt_priority) p.realtime = true;
    return p;
}

template <template <typename, std::size_t> class ReqRing,
          template <typename, std::size_t> class RespRing,
          int WaitMode>
int run_pipeline(const Options& o, const CpuPolicy& pol, const Summary& iso,
                 const std::string& isolated_list,
                 const std::string& wait_label) {
    // ------------------------------------------------------------------
    // Apply CPU tuning for the main thread.
    // ------------------------------------------------------------------
    bool pinned_main = false;
    bool realtime_main = false;
    bool mlock_ok = false;
    if (pol.mlock) mlock_ok = enable_mlockall();
    if (pol.pin && !pol.cores.empty()) pinned_main = pin_current_thread(pol.cores[0]);
    if (pol.realtime) realtime_main = enable_realtime(80);

    const bool cores_isolated =
        !isolated_list.empty() &&
        intersects(parse_cpu_list(isolated_list), pol.cores);
    std::cout << "mode queue=" << o.queue << " wait=" << wait_label
              << " cpu=" << o.cpu
              << " cores=" << (pol.cores.empty() ? std::string("none")
                                                 : format_cpu_list(pol.cores))
              << " pinned_main=" << (pinned_main ? 1 : 0)
              << " realtime=" << (realtime_main ? 1 : 0)
              << " mlockall=" << (mlock_ok ? 1 : 0)
              << " cores_isolated=" << (cores_isolated ? 1 : 0)
              << " kernel_isolated=\"" << isolated_list << "\""
              << " pace_us=" << o.pace_us << "\n";
    if (pol.pin || pol.realtime || pol.mlock || pol.irq_isolation) {
        std::string reasons;
        auto add = [&](const std::string& text) {
            if (text.empty()) return;
            if (!reasons.empty()) reasons += "; ";
            reasons += text;
        };
        add(g_rt_note);
        add(g_mlock_note);
        add(g_irq_note);
        std::cout << "caps pinned=" << (pinned_main ? 1 : 0)
                  << " realtime=" << (realtime_main ? 1 : 0)
                  << " mlockall=" << (mlock_ok ? 1 : 0)
                  << " irq_isolation_effective="
                  << (pol.irq_isolation && g_irqs_moved > 0 ? 1 : 0)
                  << " reasons=\"" << reasons << "\"\n";
    }

    // ------------------------------------------------------------------
    // End-to-end pipeline over a TCP loopback packet stream.
    // ------------------------------------------------------------------
    const int listen_fd = ::socket(AF_INET, SOCK_STREAM, 0);
    if (listen_fd < 0) { std::perror("socket"); return 1; }
    int yes = 1;
    ::setsockopt(listen_fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = 0;
    if (::bind(listen_fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
        std::perror("bind");
        return 1;
    }
    if (::listen(listen_fd, 1) != 0) { std::perror("listen"); return 1; }
    socklen_t addr_len = sizeof(addr);
    ::getsockname(listen_fd, reinterpret_cast<sockaddr*>(&addr), &addr_len);

    std::vector<QuotePacket> packets(static_cast<std::size_t>(o.samples));
    for (int i = 0; i < o.samples; ++i) {
        packets[static_cast<std::size_t>(i)] =
            make_packet(static_cast<std::uint32_t>(i));
    }

    std::thread sender([&]() {
        if (pol.pin && pol.cores.size() >= 3) pin_current_thread(pol.cores[2]);
        const int fd = ::socket(AF_INET, SOCK_STREAM, 0);
        if (fd < 0) return;
        if (::connect(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
            ::close(fd);
            return;
        }
        ::setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &yes, sizeof(yes));
        const auto start = Clock::now() + std::chrono::milliseconds(20);
        for (int i = 0; i < o.samples; ++i) {
            if (o.pace_us > 0) {
                std::this_thread::sleep_until(
                    start + std::chrono::microseconds(
                        static_cast<long long>(o.pace_us) * i));
            }
            if (!send_all(fd, &packets[static_cast<std::size_t>(i)], sizeof(QuotePacket))) {
                break;
            }
        }
        ::close(fd);
    });

    const int feed_fd = ::accept(listen_fd, nullptr, nullptr);
    if (feed_fd < 0) { std::perror("accept"); return 1; }
    ::setsockopt(feed_fd, IPPROTO_TCP, TCP_NODELAY, &yes, sizeof(yes));

    ReqRing<Decision, kQueueCapacity> requests;
    RespRing<DecisionResponse, kQueueCapacity> responses;

    std::atomic<bool> running{true};
    std::atomic<std::uint64_t> accepted_decisions{0};
    std::atomic<std::uint64_t> rejected_decisions{0};
    std::atomic<std::uint64_t> ring_full_waits{0};
    std::atomic<int> strategy_pinned{0};
    std::atomic<int> strategy_realtime{0};

    std::thread strategy([&]() {
        if (pol.pin && pol.cores.size() >= 2) {
            strategy_pinned.store(pin_current_thread(pol.cores[1]) ? 1 : 0);
        }
        if (pol.realtime) {
            strategy_realtime.store(enable_realtime(80) ? 1 : 0);
        }
        std::vector<strategy::RollingZScore> windows(8);

        auto handle = [&](const Decision& d) {
            const std::int64_t t_pop = now_ns();
            const std::size_t idx =
                d.symbol_index < windows.size() ? d.symbol_index : 0;
            auto& window = windows[idx];
            const double net = static_cast<double>(
                static_cast<std::int64_t>(d.binance_bid) -
                static_cast<std::int64_t>(d.bybit_ask));
            const double zscore = window.score(net);
            const bool ready = window.ready();
            window.push(net);
            const auto risk = strategy::evaluate_risk(
                d.candidate != 0, ready, zscore, 2.0);
            const std::int64_t t_decision = now_ns();
            if (risk.accepted) {
                accepted_decisions.fetch_add(1, std::memory_order_relaxed);
            } else {
                rejected_decisions.fetch_add(1, std::memory_order_relaxed);
            }
            DecisionResponse r{};
            r.transaction_id = d.transaction_id;
            r.execute = risk.accepted ? 1 : 0;
            r.quantity = risk.accepted ? 1U : 0U;
            r.pop_ns = t_pop;
            r.decision_ns = t_decision;
            if (!responses.try_push(r)) {
                throw std::runtime_error("response ring overflow");
            }
        };

        while (running.load(std::memory_order_relaxed)) {
            Decision d{};
            if (!requests.try_pop(d)) {
                if constexpr (WaitMode == kSpin) {
                    cpu_relax();
                    continue;
                } else if constexpr (WaitMode == kYield) {
                    std::this_thread::yield();
                    continue;
                } else {
                    const std::size_t observed = requests.wake_sequence();
                    if (!requests.try_pop(d)) {
                        requests.wait_for_data(observed);
                        continue;
                    }
                }
            }
            handle(d);
        }
    });

    Vspread_detector dut;
    dut.rst_n = 0;
    dut.clk = 0;
    dut.eval();
    dut.clk = 1;
    dut.eval();
    dut.clk = 0;
    dut.rst_n = 1;
    dut.eval();

    std::vector<std::int64_t> rtl_eval_ns;
    std::vector<std::int64_t> rtl_ready_latency_ns;
    std::vector<std::int64_t> ring_handoff_ns;
    std::vector<std::int64_t> cxx_compute_ns;
    std::vector<std::int64_t> decision_latency_ns;
    std::vector<std::int64_t> ack_latency_ns;
    rtl_eval_ns.reserve(static_cast<std::size_t>(o.samples));
    rtl_ready_latency_ns.reserve(static_cast<std::size_t>(o.samples));
    ring_handoff_ns.reserve(static_cast<std::size_t>(o.samples));
    cxx_compute_ns.reserve(static_cast<std::size_t>(o.samples));
    decision_latency_ns.reserve(static_cast<std::size_t>(o.samples));
    ack_latency_ns.reserve(static_cast<std::size_t>(o.samples));

    const std::int64_t pipe_start_ns = now_ns();
    for (int i = 0; i < o.samples; ++i) {
        QuotePacket p{};
        if (!recv_all(feed_fd, &p, sizeof(QuotePacket))) break;
        const std::int64_t t_received = now_ns();

        const std::int64_t t0 = now_ns();
        rtl_feed(dut, p);
        const std::int64_t t1 = now_ns();
        if (dut.transaction_id_o != p.transaction_id) {
            throw std::runtime_error("RTL transaction id mismatch");
        }
        rtl_ready_latency_ns.push_back(t1 - t_received);
        rtl_eval_ns.push_back(t1 - t0);

        Decision d{};
        d.symbol_index = static_cast<std::uint16_t>(p.symbol_id - 1);
        d.transaction_id = p.transaction_id;
        d.candidate = dut.candidate_valid_o ? 1 : 0;
        d.direction = static_cast<std::uint8_t>(dut.direction_o);
        d.bybit_bid = p.bybit_bid;
        d.bybit_ask = p.bybit_ask;
        d.binance_bid = p.binance_bid;
        d.binance_ask = p.binance_ask;
        d.bybit_fee_bps = p.bybit_fee_bps;
        d.binance_fee_bps = p.binance_fee_bps;
        d.net_profit_raw = signed_net_profit(dut);
        d.received_ns = t_received;
        while (!requests.try_push(d)) {
            // Queue is full: the consumer is behind. This is backpressure, not
            // a dropped packet, and it is counted.
            ring_full_waits.fetch_add(1, std::memory_order_relaxed);
            cpu_relax();
        }

        // Wait for the strategy decision. Spin without yielding so the OS does
        // not reschedule this thread mid-measurement.
        DecisionResponse r{};
        while (true) {
            if (responses.try_pop(r)) break;
            cpu_relax();
        }
        if (r.transaction_id != p.transaction_id) {
            throw std::runtime_error("decision transaction id mismatch");
        }
        const std::int64_t t_decision_observed = now_ns();
        ring_handoff_ns.push_back(r.pop_ns - t1);
        cxx_compute_ns.push_back(r.decision_ns - r.pop_ns);
        decision_latency_ns.push_back(r.decision_ns - t_received);

        rtl_ack(dut, r);
        const std::int64_t t_ack = now_ns();
        ack_latency_ns.push_back(t_ack - t_received);
        (void)t_decision_observed;
    }

    running.store(false, std::memory_order_relaxed);
    requests.wake();
    strategy.join();
    ::close(feed_fd);
    ::close(listen_fd);
    sender.join();
    dut.final();

    const Summary e2e = summarize(decision_latency_ns);
    const Summary ack = summarize(ack_latency_ns);
    const Summary rtl = summarize(rtl_eval_ns);
    const Summary rtl_ready = summarize(rtl_ready_latency_ns);
    const Summary handoff = summarize(ring_handoff_ns);
    const Summary compute = summarize(cxx_compute_ns);

    std::cout.setf(std::ios::fixed);
    std::cout.precision(1);
    std::cout << "threads_pinned=" << (pinned_main ? 1 : 0) << ","
              << strategy_pinned.load() << ","
              << (pol.pin && pol.cores.size() >= 3 ? 1 : 0)
              << " strategy_realtime=" << strategy_realtime.load() << "\n";
    std::cout << "samples=" << decision_latency_ns.size() << "\n";
    std::cout << "decisions_accepted=" << accepted_decisions.load()
              << " decisions_rejected=" << rejected_decisions.load() << "\n";
    std::cout << "ring_full_waits=" << ring_full_waits.load() << "\n";
    {
        const double seconds = static_cast<double>(now_ns() - pipe_start_ns) / 1e9;
        std::cout << "pipeline_duration_s=" << seconds
                  << " packets_per_second="
                  << (seconds > 0.0
                          ? static_cast<double>(decision_latency_ns.size()) / seconds
                          : 0.0)
                  << "\n";
    }
    std::cout << "isolated_rtl_eval_ns mean=" << iso.mean << " p50=" << iso.p50
              << " p95=" << iso.p95 << " p99=" << iso.p99 << " max=" << iso.max
              << " n=" << o.rtl_iters << "\n";
    std::cout << "pipeline_rtl_eval_ns mean=" << rtl.mean << " p50=" << rtl.p50
              << " p95=" << rtl.p95 << " p99=" << rtl.p99 << " max=" << rtl.max
              << " n=" << rtl_eval_ns.size() << "\n";
    std::cout << "packet_to_rtl_ready_us mean=" << rtl_ready.mean / 1000.0
              << " p50=" << rtl_ready.p50 / 1000.0 << " p95=" << rtl_ready.p95 / 1000.0
              << " p99=" << rtl_ready.p99 / 1000.0 << " max=" << rtl_ready.max / 1000.0
              << " n=" << rtl_ready_latency_ns.size() << "\n";
    std::cout << "rtl_ready_to_cpp_handoff_us mean=" << handoff.mean / 1000.0
              << " p50=" << handoff.p50 / 1000.0 << " p95=" << handoff.p95 / 1000.0
              << " p99=" << handoff.p99 / 1000.0 << " max=" << handoff.max / 1000.0
              << " n=" << ring_handoff_ns.size() << "\n";
    std::cout << "cpp_compute_us mean=" << compute.mean / 1000.0
              << " p50=" << compute.p50 / 1000.0 << " p95=" << compute.p95 / 1000.0
              << " p99=" << compute.p99 / 1000.0 << " max=" << compute.max / 1000.0
              << " n=" << cxx_compute_ns.size() << "\n";
    std::cout << "decision_latency_us mean=" << e2e.mean / 1000.0
              << " p50=" << e2e.p50 / 1000.0 << " p95=" << e2e.p95 / 1000.0
              << " p99=" << e2e.p99 / 1000.0 << " max=" << e2e.max / 1000.0
              << " n=" << decision_latency_ns.size() << "\n";
    std::cout << "ack_latency_us mean=" << ack.mean / 1000.0
              << " p50=" << ack.p50 / 1000.0 << " p95=" << ack.p95 / 1000.0
              << " p99=" << ack.p99 / 1000.0 << " max=" << ack.max / 1000.0
              << " n=" << ack_latency_ns.size() << "\n";
    return 0;
}

}  // namespace

int main(int argc, char** argv) {
    Verilated::commandArgs(argc, argv);
    Options o;
    try {
        o = parse_options(argc, argv);
    } catch (const std::exception& e) {
        std::cerr << "invalid arguments: " << e.what() << "\n";
        return 2;
    }
    if (o.samples <= 0 || o.pace_us < 0 || o.rtl_iters <= 0) {
        std::cerr << "invalid arguments\n";
        return 2;
    }
    CpuPolicy pol;
    try {
        pol = make_policy(o);
    } catch (const std::exception& e) {
        std::cerr << "invalid cpu mode: " << e.what() << "\n";
        return 2;
    }
    if (o.queue != "spsc" && o.queue != "mutex") {
        std::cerr << "invalid queue: " << o.queue << "\n";
        return 2;
    }
    if (o.wait != "block" && o.wait != "yield" && o.wait != "spin") {
        std::cerr << "invalid wait mode: " << o.wait << "\n";
        return 2;
    }

    // ------------------------------------------------------------------
    // 0. CPU / IRQ environment facts.
    // ------------------------------------------------------------------
    const std::string isolated_list = kernel_isolated_cpus();
    int irqs_on_cores = -1;
    int irqs_moved = 0;
    IrqGuard irq_guard;
    if (pol.pin && !pol.cores.empty()) {
        irqs_on_cores = count_irqs_on_cores(pol.cores);
        if (pol.irq_isolation) {
            irq_guard.saved = move_irqs_off_cores(pol.cores, irqs_moved);
            g_irqs_moved = irqs_moved;
        }
    }
    std::cout << "irq_isolation=" << (pol.irq_isolation ? 1 : 0)
              << " irqs_on_pinned_cores=" << irqs_on_cores
              << " irqs_moved=" << irqs_moved << "\n";

    // ------------------------------------------------------------------
    // 1. Isolated RTL evaluation microbenchmark (host CPU time of eval()).
    // ------------------------------------------------------------------
    std::vector<std::int64_t> isolated_rtl_ns;
    isolated_rtl_ns.reserve(static_cast<std::size_t>(o.rtl_iters));
    {
        Vspread_detector dut;
        dut.rst_n = 0;
        dut.clk = 0;
        dut.eval();
        dut.clk = 1;
        dut.eval();
        dut.clk = 0;
        dut.rst_n = 1;
        dut.eval();
        for (int i = 0; i < o.rtl_iters; ++i) {
            const QuotePacket p = make_packet(static_cast<std::uint32_t>(i));
            const std::int64_t t0 = now_ns();
            rtl_feed(dut, p);
            const std::int64_t t1 = now_ns();
            isolated_rtl_ns.push_back(t1 - t0);
        }
        dut.final();
    }
    const Summary iso = summarize(isolated_rtl_ns);

    int rc = 0;
    if (o.wait == "block") {
        if (o.queue == "spsc")
            rc = run_pipeline<MmapSpscRing, SpscRing, kBlock>(
                o, pol, iso, isolated_list, "block");
        else
            rc = run_pipeline<MutexRing, MutexRing, kBlock>(
                o, pol, iso, isolated_list, "block");
    } else if (o.wait == "yield") {
        if (o.queue == "spsc")
            rc = run_pipeline<MmapSpscRing, SpscRing, kYield>(
                o, pol, iso, isolated_list, "yield");
        else
            rc = run_pipeline<MutexRing, MutexRing, kYield>(
                o, pol, iso, isolated_list, "yield");
    } else {
        if (o.queue == "spsc")
            rc = run_pipeline<MmapSpscRing, SpscRing, kSpin>(
                o, pol, iso, isolated_list, "spin");
        else
            rc = run_pipeline<MutexRing, MutexRing, kSpin>(
                o, pol, iso, isolated_list, "spin");
    }
    if (!irq_guard.saved.empty()) {
        const bool restored = irq_guard.restore_all();
        std::cout << "irqs_restored=" << (restored ? 1 : 0) << " "
                  << irq_guard.saved.size() << "\n";
    }
    return rc;
}
'''


def find_repo_root() -> Path:
    candidates = [Path(__file__).resolve().parent, Path.cwd()]
    for base in candidates:
        for cand in (base, base.parent, base.parent.parent):
            if (cand / 'hardware' / 'rtl' / 'spread_detector.sv').exists():
                return cand
    raise SystemExit(
        'Could not find hardware/rtl/spread_detector.sv. '
        'Run this script from the repository root.'
    )


def run(cmd, cwd=None, capture=True):
    return subprocess.run(
        cmd, cwd=cwd, text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
    )


def parse_metrics(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('mode '):
            out['mode'] = dict(re.findall(r'([a-z0-9_]+)=([^\s]+)', line))
            continue
        if line.startswith('irq_isolation='):
            out['irq'] = dict(re.findall(r'([a-z0-9_]+)=([^\s]+)', line))
            continue
        if line.startswith('threads_pinned='):
            out['threads'] = dict(re.findall(r'([a-z0-9_]+)=([^\s]+)', line))
            continue
        m = re.match(r'^([a-z_]+)\s+(.*)$', line)
        if not m:
            m2 = re.match(r'^samples=(\d+)', line)
            if m2:
                out['samples'] = int(m2.group(1))
            continue
        key, rest = m.group(1), m.group(2)
        vals = dict(re.findall(r'([a-z0-9_]+)=([^\s]+)', rest))
        out[key] = vals
    return out


def build_binary(root: Path, build_dir: Path, keep: bool) -> Path:
    sv = root / 'hardware' / 'rtl' / 'spread_detector.sv'
    if shutil.which('verilator') is None:
        raise SystemExit('verilator not found on PATH (run inside WSL/Linux).')
    if shutil.which('g++') is None and shutil.which('c++') is None:
        raise SystemExit('g++/c++ compiler not found.')
    if build_dir.exists():
        shutil.rmtree(build_dir, ignore_errors=True)
    build_dir.mkdir(parents=True, exist_ok=True)
    harness = build_dir / 'pipeline_bench.cpp'
    harness.write_text(CPP_HARNESS)
    obj_dir = build_dir / 'obj'
    print('[build] compiling SystemVerilog + C++ harness with Verilator...')
    cmd = [
        'verilator', '--cc', '--exe', '--build', '-O3', '-j', '4',
        '--top-module', 'spread_detector',
        '--Mdir', str(obj_dir), '-o', 'pipeline_bench',
        '-CFLAGS', f'-O3 -std=c++20 -pthread -I{root / "exchange"} -I{root / "hardware" / "sim"}',
        '-LDFLAGS', '-pthread -lrt',
        str(sv), str(harness),
    ]
    result = run(cmd, cwd=build_dir)
    if result.returncode != 0:
        print(result.stdout)
        raise SystemExit('Verilator build failed.')
    binary = obj_dir / 'pipeline_bench'
    if not binary.exists():
        for cand in obj_dir.rglob('pipeline_bench'):
            binary = cand
            break
    if not binary.exists():
        raise SystemExit('Benchmark binary not produced by Verilator.')
    return binary


def make_args(samples, pace_us, rtl_iters, queue, wait, cpu, cores,
              irq_isolation, rt_priority=False):
    if cores.strip().lower() == 'none':
        core_text = ''
        cpu = 'baseline' if cpu == 'affinity' else cpu
    else:
        parts = [p.strip() for p in cores.split(',') if p.strip()]
        if len(parts) != 3:
            raise SystemExit('--cores needs three CPU numbers, e.g. 2,3,4, '
                             'or "none".')
        core_text = ','.join(parts)
    args = [f'samples={samples}', f'pace_us={pace_us}',
            f'rtl_iters={rtl_iters}', f'queue={queue}', f'wait={wait}',
            f'cpu={cpu}']
    if core_text:
        args.append(f'cores={core_text}')
    if irq_isolation is not None:
        args.append(f'irq_isolation={1 if irq_isolation else 0}')
    if rt_priority:
        args.append('rt_priority=1')
    return args


def print_summary(metrics: dict):
    print('\n[summary]')
    iso = metrics.get('isolated_rtl_eval_ns', {})
    pipe = metrics.get('pipeline_rtl_eval_ns', {})
    dec = metrics.get('decision_latency_us', {})
    ack = metrics.get('ack_latency_us', {})
    if iso:
        print(f"  RTL eval only (packet already in CPU registers): "
              f"p50={iso.get('p50')} ns, p99={iso.get('p99')} ns, "
              f"mean={iso.get('mean')} ns")
    if pipe:
        print(f"  RTL eval inside pipeline (4 Verilator evals):   "
              f"p50={pipe.get('p50')} ns, p99={pipe.get('p99')} ns")
    rr = metrics.get('packet_to_rtl_ready_us', {})
    ho = metrics.get('rtl_ready_to_cpp_handoff_us', {})
    co = metrics.get('cpp_compute_us', {})
    if rr:
        print(f"  packet received -> RTL output ready:            "
              f"p50={rr.get('p50')} us, p95={rr.get('p95')} us, "
              f"p99={rr.get('p99')} us")
    if ho:
        print(f"  RTL output ready -> C++ strategy pop:           "
              f"p50={ho.get('p50')} us, p95={ho.get('p95')} us, "
              f"p99={ho.get('p99')} us")
    if co:
        print(f"  C++ strategy compute (z-score + risk):          "
              f"p50={co.get('p50')} us, p99={co.get('p99')} us")
    if dec:
        print(f"  packet received -> RTL -> C++ decision:         "
              f"p50={dec.get('p50')} us, p95={dec.get('p95')} us, "
              f"p99={dec.get('p99')} us, max={dec.get('max')} us")
    if ack:
        print(f"  packet received -> RTL decision ack:             "
              f"p50={ack.get('p50')} us, p95={ack.get('p95')} us, "
              f"p99={ack.get('p99')} us, max={ack.get('max')} us")


def report_yosys(root: Path):
    sv = root / 'hardware' / 'rtl' / 'spread_detector.sv'
    if shutil.which('yosys') is None:
        return
    print('\n[yosys] generic synthesis (cell counts, not target LUTs)...')
    yosys_cmd = [
        'yosys', '-p',
        f'read_verilog -sv {sv}; synth -top spread_detector; stat',
    ]
    yr = run(yosys_cmd, cwd=root)
    cells = None
    wires = None
    for line in yr.stdout.splitlines():
        m = re.search(r'Number of cells:\s+(\d+)', line)
        if m:
            cells = int(m.group(1))
        m = re.search(r'Number of wires:\s+(\d+)', line)
        if m:
            wires = int(m.group(1))
    if yr.returncode == 0 and cells is not None:
        print(f'  generic Yosys cells={cells} wires={wires}'
              ' (Yosys generic gates; not Artix-7 LUT/FF counts)')
    else:
        print('  yosys run failed or no statistics parsed')


def report_vivado(root: Path):
    vivado_rpt = (root / 'fpga' / 'xilinx' / 'xilinx.runs' / 'synth_1' /
                  'spread_detector_utilization_synth.rpt')
    if not vivado_rpt.exists():
        return
    text = vivado_rpt.read_text(errors='ignore')
    lut = re.search(r'Slice LUTs\*\s*\|\s*(\d+)', text)
    reg = re.search(r'Slice Registers\s*\|\s*(\d+)', text)
    part = re.search(r'Device\s*:\s*(\S+)', text)
    if lut and reg:
        print('\n[vivado report present]')
        print(f"  device={part.group(1) if part else 'n/a'} "
              f"Slice LUTs={lut.group(1)} Slice Registers={reg.group(1)} "
              f"(post-synthesis report, no place-and-route timing)")


# The comparison set. Each row changes one part from the baseline, or combines
# them. Baseline = mutex queue + default CPU placement + yielding wait.
MATRIX = [
    ('baseline',            dict(queue='mutex', wait='yield', cpu='baseline')),
    ('spsc',                dict(queue='spsc',  wait='yield', cpu='baseline')),
    ('affinity',            dict(queue='mutex', wait='yield', cpu='affinity')),
    ('isolated',            dict(queue='mutex', wait='yield', cpu='isolated')),
    ('tuned',               dict(queue='mutex', wait='yield', cpu='tuned')),
    ('spin',                dict(queue='mutex', wait='spin',  cpu='baseline')),
    ('fully_tuned',         dict(queue='spsc',  wait='spin',  cpu='tuned')),
    ('sleeping_reference',  dict(queue='spsc',  wait='block', cpu='affinity')),
    ('baseline_saturated',  dict(queue='mutex', wait='yield', cpu='baseline',
                                 pace_us=0, samples=200000)),
    ('spsc_saturated',      dict(queue='spsc',  wait='yield', cpu='baseline',
                                 pace_us=0, samples=200000)),
    ('spin_saturated',      dict(queue='mutex', wait='spin',  cpu='baseline',
                                 pace_us=0, samples=200000)),
    ('tuned_saturated',     dict(queue='mutex', wait='spin',  cpu='tuned',
                                 pace_us=0, samples=200000)),
    ('fully_tuned_saturated', dict(queue='spsc', wait='spin', cpu='tuned',
                                   pace_us=0, samples=200000)),
]


def run_matrix(args, binary: Path, build_dir: Path):
    log_dir = Path(args.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    summary_lines = []
    for name, cfg in MATRIX:
        samples = cfg.get('samples', args.samples)
        pace_us = cfg.get('pace_us', args.pace_us)
        run_args = make_args(samples, pace_us, args.rtl_iters,
                             cfg['queue'], cfg['wait'], cfg['cpu'],
                             args.cores, cfg.get('irq_isolation'),
                             cfg.get('rt_priority', False))
        print(f'\n[matrix] {name}: ' + ' '.join(run_args))
        rr = run([str(binary)] + run_args, cwd=build_dir)
        text = rr.stdout or ''
        log_path = log_dir / f'{name}.txt'
        log_path.write_text(
            f'# name={name}\n# binary args: ' + ' '.join(run_args) + '\n' +
            '#' + '=' * 70 + '\n' + text, encoding='utf-8')
        if rr.returncode != 0:
            print(text)
            raise SystemExit(f'matrix run {name} exited with {rr.returncode}')
        metrics = parse_metrics(text)
        dec = metrics.get('decision_latency_us', {})
        ho = metrics.get('rtl_ready_to_cpp_handoff_us', {})
        co = metrics.get('cpp_compute_us', {})
        rr_ = metrics.get('packet_to_rtl_ready_us', {})
        pps = ''
        for line in text.splitlines():
            if line.startswith('pipeline_duration_s='):
                m = re.search(r'packets_per_second=([0-9.]+)', line)
                if m:
                    pps = m.group(1)
        rf = ''
        for line in text.splitlines():
            if line.startswith('ring_full_waits='):
                rf = line.split('=', 1)[1].strip()
        rows.append(dict(
            name=name, cfg=cfg, samples=samples, pace_us=pace_us,
            pps=float(pps) if pps else 0.0,
            ring_full=int(rf) if rf else 0,
            rtl_ready=rr_.get('p50', ''),
            handoff=ho.get('p50', ''),
            compute=co.get('p50', ''),
            p50=dec.get('p50', ''), p95=dec.get('p95', ''),
            p99=dec.get('p99', ''), max=dec.get('max', ''),
            log=log_path.name,
        ))
        print(f'  decision p50={dec.get("p50")} p95={dec.get("p95")} '
              f'p99={dec.get("p99")} max={dec.get("max")} us  '
              f'pps={pps}')
        for line in text.splitlines():
            if line.startswith(('mode ', 'irq_isolation=',
                                'threads_pinned=')):
                summary_lines.append(f'[{name}] {line}')

    # Markdown table.
    lines = []
    lines.append('| Config | Queue | CPU mode | Wait | Rate | '
                 'Packet->RTL p50 | Handoff p50 | Compute p50 | '
                 'Decision p50 | p95 | p99 | Max |')
    lines.append('| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | '
                 '---: | ---: | ---: |')
    for r in rows:
        lines.append(
            f"| {r['name']} | {r['cfg']['queue']} | {r['cfg']['cpu']} | "
            f"{r['cfg']['wait']} | {r['pps']:,.0f}/s | {r['rtl_ready']} us | "
            f"{r['handoff']} us | {r['compute']} us | **{r['p50']} us** | "
            f"{r['p95']} us | {r['p99']} us | {r['max']} us |"
        )
    table = '\n'.join(lines) + '\n'
    print('\n[matrix table]\n' + table)
    (log_dir / 'table.md').write_text(table, encoding='utf-8')
    (log_dir / 'modes.txt').write_text('\n'.join(summary_lines) + '\n',
                                       encoding='utf-8')
    print(f'[matrix] per-run logs and table.md written to {log_dir}')
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--samples', type=int, default=20000,
                        help='packets in the pipeline run (default: 20000)')
    parser.add_argument('--pace-us', type=int, default=200,
                        help='sender inter-packet spacing in microseconds; '
                             '0 = send as fast as the socket accepts '
                             '(default: 200)')
    parser.add_argument('--queue', choices=['spsc', 'mutex'], default='spsc',
                        help='request/response queue implementation '
                             '(default: spsc)')
    parser.add_argument('--wait', choices=['block', 'yield', 'spin'],
                        default='block',
                        help='how the strategy thread waits for a record: '
                             'block = sleep, yield = sched_yield poll, '
                             'spin = never yield (default: block)')
    parser.add_argument('--busy-poll', action='store_true',
                        help='alias for --wait spin')
    parser.add_argument('--cpu-mode',
                        choices=['baseline', 'affinity', 'isolated', 'tuned'],
                        default='affinity',
                        help='CPU placement and tuning (default: affinity)')
    parser.add_argument('--cores', default='2,3,4',
                        help='CPUs for main/strategy/sender threads, or "none" '
                             '(default: 2,3,4)')
    parser.add_argument('--irq-isolation', dest='irq_isolation',
                        action='store_true', default=None,
                        help='move IRQs off the pinned CPUs (needs root; '
                             'restored after the run)')
    parser.add_argument('--no-irq-isolation', dest='irq_isolation',
                        action='store_false',
                        help='do not move IRQs even in isolated/tuned mode')
    parser.add_argument('--rt-priority', action='store_true',
                        help='try SCHED_FIFO priority 80 for the threads (needs '
                             'root/CAP_SYS_NICE). Opt-in: it can starve the '
                             'host when threads never sleep.')
    parser.add_argument('--rtl-iters', type=int, default=200000,
                        help='iterations for the isolated RTL eval benchmark')
    parser.add_argument('--no-yosys', action='store_true',
                        help='skip the Yosys synthesis summary')
    parser.add_argument('--keep-build', action='store_true',
                        help='keep the temporary build directory')
    parser.add_argument('--log', default=None,
                        help='also write the full stdout of this run to PATH '
                             '(for example benchmark_output/latency_run.txt)')
    parser.add_argument('--matrix', action='store_true',
                        help='run the full comparison matrix instead of a '
                             'single configuration')
    parser.add_argument('--log-dir', default='benchmark_output/matrix',
                        help='directory for --matrix logs (default: '
                             'benchmark_output/matrix)')
    args = parser.parse_args()

    if args.busy_poll:
        args.wait = 'spin'

    tee = None
    if args.log and not args.matrix:
        tee = Tee(sys.stdout, Path(args.log))
        sys.stdout = tee

    root = find_repo_root()
    if args.pace_us < 0:
        raise SystemExit('--pace-us must be 0 (as fast as possible) or positive.')

    build_dir = Path(tempfile.mkdtemp(prefix='hft_pipeline_bench_'))
    binary = build_binary(root, Path(build_dir / 'build'), args.keep_build)

    if args.matrix:
        rc = run_matrix(args, binary, build_dir / 'build')
        if not args.keep_build:
            shutil.rmtree(build_dir, ignore_errors=True)
        return rc

    run_args = make_args(args.samples, args.pace_us, args.rtl_iters,
                         args.queue, args.wait, args.cpu_mode, args.cores,
                         args.irq_isolation, args.rt_priority)
    print(f'[run] ' + ' '.join(run_args))
    run_result = run([str(binary)] + run_args, cwd=build_dir / 'build')
    print((run_result.stdout or '').rstrip())
    if run_result.returncode != 0:
        raise SystemExit(f'benchmark exited with code {run_result.returncode}')

    metrics = parse_metrics(run_result.stdout)
    print_summary(metrics)
    for line in (run_result.stdout or '').splitlines():
        if line.startswith(('mode ', 'irq_isolation=', 'threads_pinned=',
                            'ring_full_waits=', 'pipeline_duration_s=')):
            print('  ' + line)

    if not args.no_yosys:
        report_yosys(root)
    report_vivado(root)

    if args.keep_build:
        print(f'\n[build dir kept] {build_dir}')
    else:
        shutil.rmtree(build_dir, ignore_errors=True)

    if tee is not None:
        sys.stdout = tee._stream
        tee.close()
        print(f'[log] raw run output written to {args.log}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
