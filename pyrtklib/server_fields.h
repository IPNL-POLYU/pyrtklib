#pragma once

#include <array>
#include <mutex>

namespace rtkbind {

// Slots 0..2 = input, 3..5 = peek, 6..7 = solution. The native worker only
// touches the byte vectors under the mutex; Python references are GIL-only.
struct ServerSession {
    explicit ServerSession(int capacity, py::object pins) :
        capacity(capacity), pins(std::move(pins)) {}
    int capacity;
    py::object pins;
    std::array<strconv_t*, 16> converters{};
    std::array<std::vector<uint8_t>, 8> buffers;
    bool failed = false;
};

struct ServerRegistry {
    std::mutex mutex;
    std::unordered_map<const void*, std::unique_ptr<ServerSession>> sessions;
};

inline ServerRegistry& servers() {
    // A module-local registry with no Python finalizers at process shutdown.
    static auto* registry = new ServerRegistry;
    return *registry;
}

inline bool server_running(const void* p) {
    auto& registry = servers();
    std::lock_guard<std::mutex> guard(registry.mutex);
    return registry.sessions.count(p) != 0;
}

inline bool converter_busy(const strconv_t* p) {
    auto& registry = servers();
    std::lock_guard<std::mutex> guard(registry.mutex);
    for (auto& item : registry.sessions) {
        const auto& slots = item.second->converters;
        if (std::find(slots.begin(), slots.end(), p) != slots.end()) return true;
    }
    return false;
}

inline void forget_server(const void* server) {
    // Drop pins outside the lock: DECREF can invoke another native destructor.
    std::unique_ptr<ServerSession> retired;
    auto& registry = servers();
    std::lock_guard<std::mutex> guard(registry.mutex);
    auto it = registry.sessions.find(server);
    if (it == registry.sessions.end()) return;
    retired = std::move(it->second);
    registry.sessions.erase(it);
}

template<class Start>
int start_server(const void* server, std::unique_ptr<ServerSession> session, Start start) {
    auto& registry = servers();
    {
        std::lock_guard<std::mutex> guard(registry.mutex);
        if (registry.sessions.count(server)) return 0;
        registry.sessions.emplace(server, std::move(session));
    }
    int status = start();
    if (!status) forget_server(server);
    return status;
}

// Called only from the instrumented C sources. Never propagate an exception
// through the C ABI or acquire the GIL from a worker.
extern "C" void pyrtk_publish(const void* server, int slot, const unsigned char* data, int size) noexcept {
    auto& registry = servers();
    std::lock_guard<std::mutex> guard(registry.mutex);
    auto it = registry.sessions.find(server);
    if (it == registry.sessions.end()) return;
    auto& s = *it->second;
    if (slot < 0 || slot >= 8 || size < 0 || size > s.capacity || (size && !data)) {
        s.failed = true;
        return;
    }
    auto& bytes = s.buffers[slot];
    try {
        if (!size) bytes.clear();
        else bytes.assign(data, data + size);
    } catch (...) {
        s.failed = true;
    }
}

inline py::object server_bytes(const void* server, int first, int count) {
    std::array<std::vector<uint8_t>, 3> copy;
    bool active, failed;
    {
        auto& registry = servers();
        std::lock_guard<std::mutex> guard(registry.mutex);
        auto it = registry.sessions.find(server);
        active = it != registry.sessions.end();
        failed = active && it->second->failed;
        if (active && !failed) {
            for (int i = 0; i < count; ++i) copy[i] = it->second->buffers[first+i];
        }
    }
    if (failed) throw std::runtime_error("Server buffer snapshot unavailable");
    py::tuple result(count);
    for (int i = 0; i < count; ++i) {
        if (!active) result[i] = py::none();
        else {
            const auto& bytes = copy[i];
            py::bytes backing(bytes.empty() ? "" : reinterpret_cast<const char*>(bytes.data()), bytes.size());
            result[i] = py::module_::import("numpy").attr("frombuffer")(backing, "uint8");
        }
    }
    if (count == 1) return result[0];
    return result;
}

// Copy only stable configuration. Decoder state belongs to the worker and
// must never be exposed by reference, including after stop or restart.
struct ConverterConfig {
    int itype, otype, stasel, nmsg;
    int msgs[32];
    double tint[32];
};

template<class D, class S>
void copy_messages(D& dst, const S& src) {
    dst.nmsg = std::clamp(src.nmsg, 0, 32);
    std::copy_n(src.msgs, dst.nmsg, dst.msgs);
    std::copy_n(src.tint, dst.nmsg, dst.tint);
}

inline py::tuple server_converters(const strsvr_t& svr) {
    std::array<ConverterConfig, 16> config{};
    std::array<bool, 16> present{};
    {
        auto& registry = servers();
        std::lock_guard<std::mutex> guard(registry.mutex);
        auto it = registry.sessions.find(&svr);
        if (it != registry.sessions.end()) {
            for (size_t i = 0; i < config.size(); ++i) {
                auto src = it->second->converters[i];
                if (!src) continue;
                present[i] = true;
                auto& c = config[i];
                c.itype = src->itype;
                c.otype = src->otype;
                c.stasel = src->stasel;
#ifdef MAX_CODE_BIASES
                copy_messages(c, src->out);
#else
                copy_messages(c, *src);
#endif
            }
        }
    }
    py::tuple slots(16);
    for (size_t i = 0; i < config.size(); ++i) {
        if (!present[i]) { slots[i] = py::none(); continue; }
        auto obj = py::type::of<strconv_t>()();
        auto& dst = obj.cast<strconv_t&>();
        auto& c = config[i];
        dst.itype = c.itype;
        dst.otype = c.otype;
        dst.stasel = c.stasel;
#ifdef MAX_CODE_BIASES
        copy_messages(dst.out, c);
#else
        copy_messages(dst, c);
#endif
        slots[i] = obj;
    }
    return slots;
}

inline py::tuple gis_layers(const gis_t& gis) {
    // Copy only the linked-list topology and type tags before any Python
    // allocation. The payload is an opaque void* and is never exported.
    std::array<std::vector<int>, MAXGISLAYER> tags;
    for (int i = 0; i < MAXGISLAYER; ++i)
        for (auto node = gis.data[i]; node; node = node->next)
            tags[i].push_back(node->type);
    py::tuple layers(MAXGISLAYER);
    for (int i = 0; i < MAXGISLAYER; ++i) {
        py::object head = py::none();
        for (auto it = tags[i].rbegin(); it != tags[i].rend(); ++it) {
            auto node = py::type::of<gisd_t>()();
            node.attr("type") = *it;
            if (!head.is_none()) node.attr("next") = head;
            head = std::move(node);
        }
        layers[i] = head;
    }
    return layers;
}

template<class T>
inline void check_strings(T** strings, size_t n, size_t limit) {
    for (size_t i = 0; i < n; ++i) {
        if (strings[i] && std::strlen(strings[i]) >= limit)
            throw py::value_error("Server string exceeds RTKLIB field size");
    }
}

inline int server_count(const void* server, int slot) {
    auto& registry = servers();
    std::lock_guard<std::mutex> guard(registry.mutex);
    auto it = registry.sessions.find(server);
    return it == registry.sessions.end() ? 0 : static_cast<int>(it->second->buffers[slot].size());
}

inline py::object server_counts(const void* server, int first, int count) {
    py::array_t<int> a(count);
    for (int i = 0; i < count; ++i) a.mutable_data()[i] = server_count(server, first+i);
    return make_readonly(std::move(a));
}

template<class T>
inline py::object managed_column(py::object self, const char* name, int width) {
    auto n = static_cast<py::ssize_t>(self.cast<const CArray<T>&>().size());
    std::vector<py::ssize_t> shape{n};
    if (width) shape.push_back(width);
    py::array_t<int> values(shape);
    for (py::ssize_t i = 0; i < n; ++i) {
        auto value = self[py::int_(i)].attr(name).cast<py::object>();
        if (width) {
            auto a = value.cast<py::array_t<int>>();
            if (a.size() != width) throw py::value_error("Invalid counter dimensions");
            std::copy_n(a.data(), width, values.mutable_data() + i * width);
        } else values.mutable_data()[i] = value.cast<int>();
    }
    return make_readonly(std::move(values));
}

} // namespace rtkbind
