// reDroid 自带的 OMX 插件加载此核心。只接受 Android Surface 的 GBM 元数据。
#include <OMX_Component.h>
#include <android/log.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <atomic>
#include <condition_variable>
#include <cstring>
#include <deque>
#include <mutex>
#include <thread>
#include <new>

namespace {
constexpr char name[] = "OMX.redroid.h264.encoder";
constexpr char role[] = "video_encoder.avc";
constexpr OMX_INDEXTYPE metadata = OMX_IndexVendorStartUnused;
constexpr unsigned capacity = 4 << 20;
using Header = OMX_BUFFERHEADERTYPE;
using Error = OMX_ERRORTYPE;
using Guard = std::lock_guard<std::mutex>;
struct Gralloc { uint32_t type; const uint32_t *handle; };
static_assert(sizeof(Gralloc) == 8, "本镜像的媒体服务使用 32 位 ARM ABI");

template<class T> void init(T &v) {
    v = {};
    v.nSize = sizeof(T);
    v.nVersion.s.nVersionMajor = 1;
    v.nVersion.s.nVersionMinor = 0;
}

struct Encoder : OMX_COMPONENTTYPE {
    OMX_CALLBACKTYPE cb;
    OMX_PARAM_PORTDEFINITIONTYPE port[2];
    OMX_VIDEO_PARAM_AVCTYPE avc;
    OMX_VIDEO_PARAM_BITRATETYPE rate;
    std::mutex mutex;
    std::condition_variable ready;
    std::deque<Header *> queue[2];
    unsigned count[2]{};
    OMX_STATETYPE state = OMX_StateLoaded, target = OMX_StateLoaded;
    unsigned flush = 0;
    bool stop = false, failed = false, opaque = false;
    std::atomic<bool> idr{false};
    int fd = -1;
    std::thread worker;

    Encoder(OMX_CALLBACKTYPE *callbacks, void *user) : OMX_COMPONENTTYPE{}, cb(*callbacks) {
        nSize = sizeof(OMX_COMPONENTTYPE);
        nVersion.s.nVersionMajor = 1;
        pApplicationPrivate = user;
        for (unsigned i = 0; i < 2; ++i) {
            auto &p = port[i];
            init(p);
            p.nPortIndex = i;
            p.eDir = i ? OMX_DirOutput : OMX_DirInput;
            p.bEnabled = OMX_TRUE;
            p.eDomain = OMX_PortDomainVideo;
            p.nBufferCountActual = p.nBufferCountMin = 4;
            p.nBufferSize = i ? capacity : sizeof(Gralloc);
            auto &v = p.format.video;
            v.cMIMEType = const_cast<char *>(i ? "video/avc" : "video/raw");
            v.nFrameWidth = v.nStride = 640;
            v.nFrameHeight = v.nSliceHeight = 480;
            v.xFramerate = 60 << 16;
            v.nBitrate = 8000000;
            v.eColorFormat = i ? OMX_COLOR_FormatUnused : OMX_COLOR_FormatAndroidOpaque;
            v.eCompressionFormat = i ? OMX_VIDEO_CodingAVC : OMX_VIDEO_CodingUnused;
        }
        init(avc);
        avc.nPortIndex = 1;
        avc.eProfile = OMX_VIDEO_AVCProfileHigh;
        avc.eLevel = OMX_VIDEO_AVCLevel52;
        avc.nRefFrames = 1;
        avc.bFrameMBsOnly = OMX_TRUE;
        init(rate);
        rate.nPortIndex = 1;
        rate.eControlRate = OMX_Video_ControlRateConstant;
        rate.nTargetBitrate = port[1].format.video.nBitrate;
    }

    bool connectHost() {
        sockaddr_un addr{.sun_family=AF_UNIX, .sun_path="/vendor/etc/scrmux/encode.sock"};
        fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
        timeval timeout{12, 0};
        auto &v = port[0].format.video;
        uint32_t hello[]{v.nFrameWidth, v.nFrameHeight, v.xFramerate >> 16, rate.nTargetBitrate};
        return fd >= 0 && !setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) &&
            !setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) &&
            !connect(fd, reinterpret_cast<sockaddr *>(&addr), sizeof(addr)) &&
            send(fd, hello, sizeof(hello), MSG_NOSIGNAL) == sizeof(hello);
    }

    bool encode(Header *in, Header *out, Header *config) {
        if (!opaque || in->nFilledLen != sizeof(Gralloc) || in->nOffset || in->nAllocLen < sizeof(Gralloc)) return false;
        Gralloc g;
        memcpy(&g, in->pBuffer, sizeof(g));
        auto h = g.handle;
        if (g.type != 1 || !h || h[0] != 12 || h[1] != 1 || h[2] != 12) return false;
        if (fd < 0 && !connectHost()) return false;
        uint8_t key = idr.exchange(false);
        iovec parts[]{{const_cast<uint32_t *>(h), 64}, {&key, 1}};
        alignas(cmsghdr) char control[CMSG_SPACE(sizeof(int))]{};
        msghdr msg{};
        msg.msg_iov = parts;
        msg.msg_iovlen = 2;
        msg.msg_control = control;
        msg.msg_controllen = sizeof(control);
        auto c = CMSG_FIRSTHDR(&msg);
        c->cmsg_level = SOL_SOCKET;
        c->cmsg_type = SCM_RIGHTS;
        c->cmsg_len = CMSG_LEN(sizeof(int));
        memcpy(CMSG_DATA(c), h + 3, sizeof(int));
        uint32_t reply[3];
        if (sendmsg(fd, &msg, MSG_NOSIGNAL) != 65 || recv(fd, reply, sizeof(reply), MSG_WAITALL) != sizeof(reply) ||
            !!reply[0] != !!config || !reply[1] || reply[2] > 1) return false;
        auto fill = [&](Header *b, uint32_t len, unsigned flags) {
            b->nTimeStamp = in->nTimeStamp;
            b->nOffset = 0;
            b->nFlags = flags | OMX_BUFFERFLAG_ENDOFFRAME;
            if (len > b->nAllocLen || recv(fd, b->pBuffer, len, MSG_WAITALL) != (ssize_t)len) return false;
            b->nFilledLen = len;
            return true;
        };
        return (!config || fill(config, reply[0], OMX_BUFFERFLAG_CODECCONFIG)) &&
            fill(out, reply[1], (reply[2] ? OMX_BUFFERFLAG_SYNCFRAME : 0) | (in->nFlags & OMX_BUFFERFLAG_EOS));
    }

    void run() {
        std::unique_lock lock(mutex);
        auto take = [&](int i) { auto b = queue[i].front(); queue[i].pop_front(); return b; };
        auto done = [&](int i, Header *b) {
            if (!i) cb.EmptyBufferDone(this, pApplicationPrivate, b);
            else cb.FillBufferDone(this, pApplicationPrivate, b);
        };
        auto event = [&](OMX_EVENTTYPE type, unsigned a, unsigned b) {
            lock.unlock();
            cb.EventHandler(this, pApplicationPrivate, type, a, b, nullptr);
            lock.lock();
        };
        while (!stop) {
            if (flush || (target == OMX_StateIdle && state == OMX_StateExecuting)) {
                unsigned mask = flush ? flush : 3;
                for (int i = 0; i < 2; ++i) {
                    if (!(mask & (1u << i))) continue;
                    std::deque<Header *> pending;
                    pending.swap(queue[i]);
                    lock.unlock();
                    for (auto b : pending) { b->nFilledLen = b->nFlags = 0; done(i, b); }
                    lock.lock();
                    if (flush) event(OMX_EventCmdComplete, OMX_CommandFlush, i);
                }
                if (flush) { flush = 0; idr = true; continue; }
                if (fd >= 0) { close(fd); fd = -1; }
            }
            if (target != state && !(state == OMX_StateLoaded && !(port[0].bPopulated && port[1].bPopulated)) &&
                !(target == OMX_StateLoaded && (count[0] || count[1]))) {
                state = target;
                event(OMX_EventCmdComplete, OMX_CommandStateSet, state);
                continue;
            }
            if (state != OMX_StateExecuting || failed || queue[0].empty() || queue[1].size() < (fd < 0 ? 2u : 1u)) {
                ready.wait(lock);
                continue;
            }
            auto in = take(0);
            auto config = fd < 0 && in->nFilledLen ? take(1) : nullptr;
            auto out = take(1);
            lock.unlock();
            bool ok = true;
            if (!in->nFilledLen && (in->nFlags & OMX_BUFFERFLAG_EOS)) {
                out->nOffset = out->nFilledLen = 0;
                out->nTimeStamp = in->nTimeStamp;
                out->nFlags = OMX_BUFFERFLAG_EOS;
            } else if (!encode(in, out, config)) {
                __android_log_print(ANDROID_LOG_ERROR, "ScrmuxOMX", "硬编失败，检查宿主服务及画面布局后重连：fd=%d，输入=%u，errno=%d", fd, in->nFilledLen, errno);
                ok = false;
                out->nFilledLen = out->nFlags = 0;
                if (config) config->nFilledLen = config->nFlags = 0;
            }
            done(0, in);
            if (config) done(1, config);
            done(1, out);
            lock.lock();
            if (!ok) { failed = true; event(OMX_EventError, OMX_ErrorHardware, 0); }
        }
        if (fd >= 0) close(fd);
    }

    Error param(OMX_INDEXTYPE index, void *ptr, bool set) {
        Guard guard(mutex);
        auto base = static_cast<OMX_PARAM_U32TYPE *>(ptr);
        if (!base || base->nSize < 12) return OMX_ErrorBadParameter;
        if (set && state != OMX_StateLoaded) return OMX_ErrorIncorrectStateOperation;
        if (index == OMX_IndexParamStandardComponentRole) {
            auto r = static_cast<OMX_PARAM_COMPONENTROLETYPE *>(ptr);
            if (base->nSize < sizeof(*r)) return OMX_ErrorBadParameter;
            if (!set) memcpy(r->cRole, role, sizeof(role));
            return memcmp(r->cRole, role, sizeof(role)) ? OMX_ErrorUnsupportedSetting : OMX_ErrorNone;
        }
        unsigned i = base->nPortIndex;
        if (i > 1) return OMX_ErrorUnsupportedIndex;
        auto &p = port[i];
        auto &v = p.format.video;
        if (index == metadata && !i && set && base->nSize >= sizeof(*base)) {
            opaque = base->nU32 != 0;
        } else if (index == OMX_IndexParamPortDefinition && base->nSize >= sizeof(p)) {
            auto &d = *static_cast<OMX_PARAM_PORTDEFINITIONTYPE *>(ptr);
            if (!set) d = p;
            else {
                auto &a = d.format.video;
                if (d.nBufferCountActual < p.nBufferCountMin || d.nBufferCountActual > 32 ||
                    a.eColorFormat != v.eColorFormat || a.eCompressionFormat != v.eCompressionFormat ||
                    a.nFrameWidth < 200 || a.nFrameHeight < 200 || a.nFrameWidth > 3840 || a.nFrameHeight > 3840 ||
                    ((a.nFrameWidth | a.nFrameHeight) & 1)) return OMX_ErrorUnsupportedSetting;
                p.nBufferCountActual = d.nBufferCountActual;
                v.nFrameWidth = a.nFrameWidth; v.nFrameHeight = a.nFrameHeight;
                v.nStride = a.nFrameWidth; v.nSliceHeight = a.nFrameHeight;
                if (!i) v.xFramerate = a.xFramerate;
                else v.nBitrate = rate.nTargetBitrate = a.nBitrate;
            }
        } else if (index == OMX_IndexParamVideoPortFormat && base->nSize >= sizeof(OMX_VIDEO_PARAM_PORTFORMATTYPE)) {
            auto &f = *static_cast<OMX_VIDEO_PARAM_PORTFORMATTYPE *>(ptr);
            if (!set && f.nIndex) return OMX_ErrorNoMore;
            if (set && (f.eColorFormat != v.eColorFormat || f.eCompressionFormat != v.eCompressionFormat)) return OMX_ErrorUnsupportedSetting;
            f.eCompressionFormat = v.eCompressionFormat; f.eColorFormat = v.eColorFormat; f.xFramerate = v.xFramerate;
        } else if (index == OMX_IndexParamVideoProfileLevelQuerySupported && i && !set && base->nSize >= sizeof(OMX_VIDEO_PARAM_PROFILELEVELTYPE)) {
            auto &q = *static_cast<OMX_VIDEO_PARAM_PROFILELEVELTYPE *>(ptr);
            if (q.nProfileIndex) return OMX_ErrorNoMore;
            q.eProfile = OMX_VIDEO_AVCProfileHigh; q.eLevel = OMX_VIDEO_AVCLevel52;
        } else if (index == OMX_IndexParamVideoAvc && i && base->nSize >= sizeof(avc)) {
            auto &a = *static_cast<OMX_VIDEO_PARAM_AVCTYPE *>(ptr);
            if (set) avc = a; else a = avc;
        } else if (index == OMX_IndexParamVideoBitrate && i && base->nSize >= sizeof(rate)) {
            auto &r = *static_cast<OMX_VIDEO_PARAM_BITRATETYPE *>(ptr);
            if (set) rate = r; else r = rate;
        } else return OMX_ErrorUnsupportedIndex;
        return OMX_ErrorNone;
    }

    Error enqueue(int i, Header *b) {
        Guard guard(mutex);
        if (!b || queue[i].size() >= count[i] || state != OMX_StateExecuting) return OMX_ErrorIncorrectStateOperation;
        queue[i].push_back(b);
        ready.notify_one();
        return OMX_ErrorNone;
    }
};
Encoder &self(void *h) { return *static_cast<Encoder *>(h); }
}

extern "C" {
Error OMX_Init() { return OMX_ErrorNone; }
Error OMX_Deinit() { return OMX_ErrorNone; }
Error OMX_ComponentNameEnum(char *s, OMX_U32 n, OMX_U32 i) {
    if (i) return OMX_ErrorNoMore;
    if (!s || n < sizeof(name)) return OMX_ErrorBadParameter;
    memcpy(s, name, sizeof(name));
    return OMX_ErrorNone;
}
Error OMX_GetRolesOfComponent(char *s, OMX_U32 *n, OMX_U8 **roles) {
    if (!s || strcmp(s, name) || !n) return OMX_ErrorInvalidComponentName;
    *n = 1;
    if (roles) memcpy(*roles, role, sizeof(role));
    return OMX_ErrorNone;
}
Error OMX_GetHandle(void **out, char *s, void *user, OMX_CALLBACKTYPE *cb) {
    if (!s || strcmp(s, name) || !out || !cb) return OMX_ErrorInvalidComponentName;
    auto e = new(std::nothrow) Encoder(cb, user);
    if (!e) return OMX_ErrorInsufficientResources;
    e->GetState = [](void *h, OMX_STATETYPE *p) { auto &x = self(h); Guard g(x.mutex); *p = x.state; return OMX_ErrorNone; };
    e->GetExtensionIndex = [](void *, char *s, OMX_INDEXTYPE *p) {
        if (strcmp(s, "OMX.google.android.index.storeMetaDataInBuffers")) return OMX_ErrorUnsupportedIndex;
        *p = metadata;
        return OMX_ErrorNone;
    };
    e->GetParameter = [](void *h, OMX_INDEXTYPE i, void *p) { return self(h).param(i, p, false); };
    e->SetParameter = [](void *h, OMX_INDEXTYPE i, void *p) { return self(h).param(i, p, true); };
    e->GetConfig = [](void *, OMX_INDEXTYPE, void *) { return OMX_ErrorUnsupportedIndex; };
    e->SetConfig = [](void *h, OMX_INDEXTYPE i, void *) {
        if (i != OMX_IndexConfigVideoIntraVOPRefresh) return OMX_ErrorUnsupportedIndex;
        self(h).idr = true;
        return OMX_ErrorNone;
    };
    e->SendCommand = [](void *h, OMX_COMMANDTYPE cmd, OMX_U32 val, void *) {
        auto &x = self(h); Guard g(x.mutex);
        if (cmd == OMX_CommandStateSet && val >= OMX_StateLoaded && val <= OMX_StateExecuting) x.target = OMX_STATETYPE(val);
        else if (cmd == OMX_CommandFlush && (val < 2 || val == OMX_ALL)) x.flush = val == OMX_ALL ? 3 : 1u << val;
        else return OMX_ErrorNotImplemented;
        x.ready.notify_one();
        return OMX_ErrorNone;
    };
    e->UseBuffer = [](void *h, Header **out, OMX_U32 i, void *app, OMX_U32 len, OMX_U8 *data) {
        auto &x = self(h); Guard g(x.mutex);
        if (i > 1 || !data || !out || len < x.port[i].nBufferSize || x.count[i] >= x.port[i].nBufferCountActual) return OMX_ErrorBadParameter;
        auto b = new(std::nothrow) Header;
        if (!b) return OMX_ErrorInsufficientResources;
        init(*b);
        b->pBuffer = data; b->nAllocLen = len; b->pAppPrivate = app;
        b->nInputPortIndex = i ? OMX_ALL : 0; b->nOutputPortIndex = i ? 1 : OMX_ALL;
        *out = b;
        if (++x.count[i] == x.port[i].nBufferCountActual) x.port[i].bPopulated = OMX_TRUE;
        x.ready.notify_one();
        return OMX_ErrorNone;
    };
    e->FreeBuffer = [](void *h, OMX_U32 i, Header *b) {
        auto &x = self(h); Guard g(x.mutex);
        if (i > 1 || !x.count[i]) return OMX_ErrorBadParameter;
        --x.count[i]; x.port[i].bPopulated = OMX_FALSE;
        delete b;
        x.ready.notify_one();
        return OMX_ErrorNone;
    };
    e->AllocateBuffer = [](void *, Header **, OMX_U32, void *, OMX_U32) { return OMX_ErrorUnsupportedSetting; };
    e->EmptyThisBuffer = [](void *h, Header *b) { return self(h).enqueue(0, b); };
    e->FillThisBuffer = [](void *h, Header *b) { return self(h).enqueue(1, b); };
    e->worker = std::thread(&Encoder::run, e);
    *out = e;
    return OMX_ErrorNone;
}
Error OMX_FreeHandle(void *h) {
    auto &x = self(h);
    { Guard g(x.mutex); x.stop = true; x.ready.notify_one(); }
    x.worker.join();
    delete &x;
    return OMX_ErrorNone;
}
}
