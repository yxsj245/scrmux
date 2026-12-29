// reDroid 单主屏 HWC2。所有图层交给 SurfaceFlinger 的 RenderEngine 合成。
#include <errno.h>
#include <poll.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/system_properties.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

// Android libhardware 的 LP64 公共 ABI，NDK 不随附平台私有头文件。
typedef uint64_t Id;
typedef uint32_t U;
typedef void (*Fn)(void);
typedef struct Module Module;
typedef struct Device Device;
typedef struct { int (*open)(Module *, const char *, Device **); } Methods;
struct Module {
    U tag;
    uint16_t api, hal;
    const char *id, *name, *author;
    Methods *methods;
    void *dso;
    Id reserved[25];
};
struct Device {
    U tag, version;
    Module *module;
    Id reserved[12];
    int (*close)(Device *);
    void (*capabilities)(Device *, U *, int *);
    Fn (*function)(Device *, int);
};
_Static_assert(sizeof(Module)==248 && sizeof(Device)==136, "HWC LP64");
enum { BAD_CONFIG=1, BAD_DISPLAY, BAD_LAYER, BAD_PARAMETER, CHANGES, NO_RESOURCES,
       NOT_VALIDATED, UNSUPPORTED };
enum { HOTPLUG=1, REFRESH, VSYNC, CLIENT=1, MAX_LAYERS=256 };
static struct { Fn fn; void *data; } callbacks[4];
static pthread_mutex_t guard=PTHREAD_MUTEX_INITIALIZER;
static pthread_t thread;
static atomic_int running, vsync;
static atomic_uint mode;
static int dpi, period, control=-1, listener=-1, stream=-1, fence=-1;
static const int *target;
static int layers[MAX_LAYERS+1];

static int listen_at(const char *name) {
    struct sockaddr_un addr={.sun_family=AF_UNIX};
    strcpy(addr.sun_path,name);
    int fd=socket(AF_UNIX,SOCK_STREAM|SOCK_NONBLOCK|SOCK_CLOEXEC,0);
    if (fd<0) return -1;
    unlink(name);
    if (bind(fd,(void *)&addr,sizeof(addr)) || chmod(name,0600) || listen(fd,2)) {
        close(fd);
        return -1;
    }
    return fd;
}

static int valid(U w,U h) {
    return w>=200 && h>=200 && w<=3840 && h<=3840 && (w<=2160 || h<=2160) && !((w|h)&1);
}

static void resize_display(int fd) {
    U size[2];
    struct timeval timeout={0,100000};
    setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&timeout,sizeof(timeout));
    if (recv(fd,size,sizeof(size),MSG_WAITALL)!=sizeof(size) || !valid(size[0],size[1])) return;
    U next=size[0]<<16 | size[1];
    pthread_mutex_lock(&guard);
    if (callbacks[HOTPLUG].fn) {
        // 同一主屏重新报告已连接，让框架重新枚举模式，不能先拔掉主屏。
        if (atomic_exchange(&mode,next)!=next)
            ((void (*)(void *,Id,int))callbacks[HOTPLUG].fn)(callbacks[HOTPLUG].data,0,1);
        send(fd,"1",1,MSG_NOSIGNAL);
    }
    pthread_mutex_unlock(&guard);
}

static void *events(void *unused) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC,&ts);
    int64_t next=ts.tv_sec*1000000000LL+ts.tv_nsec;
    while (running) {
        int fd=accept4(control,NULL,NULL,SOCK_CLOEXEC);
        if (fd>=0) { resize_display(fd); close(fd); }
        clock_gettime(CLOCK_MONOTONIC,&ts);
        int64_t now=ts.tv_sec*1000000000LL+ts.tv_nsec;
        if (vsync) {
            pthread_mutex_lock(&guard);
            if (callbacks[VSYNC].fn)
                ((void (*)(void *,Id,int64_t))callbacks[VSYNC].fn)(callbacks[VSYNC].data,0,now);
            pthread_mutex_unlock(&guard);
        }
        do next+=period; while (next<=now);
        ts=(struct timespec){next/1000000000,next%1000000000};
        clock_nanosleep(CLOCK_MONOTONIC,TIMER_ABSTIME,&ts,NULL);
    }
    return NULL;
}

static int callback(Device *d,int kind,void *data,Fn fn) {
    if (kind<1 || kind>3) return BAD_PARAMETER;
    pthread_mutex_lock(&guard);
    callbacks[kind].data=data;
    callbacks[kind].fn=fn;
    if (kind==HOTPLUG && fn) ((void (*)(void *,Id,int))fn)(data,0,1);
    pthread_mutex_unlock(&guard);
    return 0;
}

static int attribute(Device *d,Id id,U config,int key,int *value) {
    if (id) return BAD_DISPLAY;
    switch (key) {
        case 1: *value=config>>16; break;
        case 2: *value=config&65535; break;
        case 3: *value=period; break;
        case 4: case 5: *value=dpi*1000; break;
        default: return BAD_PARAMETER;
    }
    return 0;
}
static int active(Device *d,Id id,U *out) { *out=mode; return id?BAD_DISPLAY:0; }
static int configs(Device *d,Id id,U *count,U *out) {
    if (out && *count) *out=mode;
    *count=1;
    return id?BAD_DISPLAY:0;
}
static int set_mode(Device *d,Id id,U config) { return config==mode?0:BAD_CONFIG; }
static int colors(Device *d,Id id,U *count,int *out) {
    if (out && *count) *out=0;
    *count=1;
    return 0;
}
static int name(Device *d,Id id,U *len,char *out) {
    if (!out) *len=7;
    else { if (*len>7) *len=7; memcpy(out,"reDroid",*len); }
    return 0;
}
static int hdr(Device *d,Id id,U *n,int *types,float *a,float *b,float *c) {
    *n=0; *a=*b=*c=0; return 0;
}
static int physical(Device *d,Id id,int *type) { *type=1; return id?BAD_DISPLAY:0; }
static int empty(Device *d,Id id,U *n) { *n=0; return 0; }
static int requests(Device *d,Id id,int *flags,U *n) { *flags=0; *n=0; return 0; }
static int enable(Device *d,Id id,int on) { vsync=on==1; return 0; }
static int ok(void) { return 0; }
static int unsupported(void) { return UNSUPPORTED; }
static void dump(Device *d,U *len,char *out) { *len=0; }
static void capabilities(Device *d,U *n,int *out) {
    if (out && *n) *out=3; // 无物理扫描输出，呈现围栏不可用。
    *n=1;
}
static int create(Device *d,Id id,Id *layer) {
    for (int i=1;i<=MAX_LAYERS;i++) if (!layers[i]) {
        layers[i]=CLIENT; *layer=i; return 0;
    }
    return NO_RESOURCES;
}
static int composition(Device *d,Id id,Id layer,int type) {
    if (!layer || layer>MAX_LAYERS || !layers[layer]) return BAD_LAYER;
    layers[layer]=type; return 0;
}
static int destroy(Device *d,Id id,Id layer) { return composition(d,id,layer,0); }
static int changes(Device *d,Id id,U *count,Id *out,int *types) {
    U n=0;
    for (int i=1;i<=MAX_LAYERS;i++) if (layers[i] && layers[i]!=CLIENT) {
        if (out && types && n<*count) { out[n]=i; types[n]=CLIENT; }
        n++;
    }
    *count=n; return 0;
}
static int validate(Device *d,Id id,U *types,U *req) {
    changes(d,id,types,NULL,NULL); *req=0; return *types?CHANGES:0;
}
static int accept_changes(Device *d,Id id) {
    for (int i=1;i<=MAX_LAYERS;i++) if (layers[i]) layers[i]=CLIENT;
    return 0;
}
static int buffer(Device *d,Id id,Id layer,void *handle,int fd) {
    if (fd>=0) close(fd);
    return 0;
}
static int client(Device *d,Id id,const int *handle,int fd) {
    if (fence>=0) close(fence);
    target=handle; fence=fd; return 0;
}

static int deliver(void) {
    // 保持旧采集器的 64 字节 GBM 描述和单个 SCM_RIGHTS 文件描述符。
    if (target[0]!=12 || target[1]!=1 || target[2]!=12) return -1;
    char pad=0;
    struct iovec io[]={{(void *)target,64},{&pad,1}};
    union { struct cmsghdr align; char bytes[CMSG_SPACE(sizeof(int))]; } ctrl={0};
    struct msghdr msg={.msg_iov=io,.msg_iovlen=2,.msg_control=ctrl.bytes,.msg_controllen=sizeof(ctrl)};
    struct cmsghdr *c=CMSG_FIRSTHDR(&msg);
    c->cmsg_level=SOL_SOCKET; c->cmsg_type=SCM_RIGHTS; c->cmsg_len=CMSG_LEN(sizeof(int));
    memcpy(CMSG_DATA(c),target+3,sizeof(int));
    if (sendmsg(stream,&msg,MSG_NOSIGNAL)!=65) return -1;
    struct pollfd p={stream,POLLIN,0};
    return poll(&p,1,900)==1 && read(stream,&pad,1)==1 && pad==1?0:-1;
}
static int present(Device *d,Id id,int *release) {
    *release=-1;
    if (fence>=0) {
        struct pollfd p={fence,POLLIN,0};
        int rc;
        do rc=poll(&p,1,2000); while (rc<0 && errno==EINTR);
        close(fence); fence=-1;
        if (rc<=0 || !(p.revents&POLLIN)) return NO_RESOURCES;
    }
    if (stream<0) stream=accept4(listener,NULL,NULL,SOCK_NONBLOCK|SOCK_CLOEXEC);
    if (stream>=0 && target && deliver()) { close(stream); stream=-1; }
    return 0;
}

// 按 hwcomposer2.h 中 HWC2_FUNCTION_* 的固定编号排列。仅实现 2.0。
static Fn function(Device *d,int op) {
    static const Fn table[]={NULL,
        (Fn)accept_changes,(Fn)create,(Fn)unsupported,(Fn)destroy,(Fn)unsupported,
        (Fn)dump,(Fn)active,(Fn)changes,(Fn)ok,(Fn)colors,
        (Fn)attribute,(Fn)configs,(Fn)name,(Fn)requests,(Fn)physical,
        (Fn)empty,(Fn)hdr,(Fn)ok,(Fn)empty,(Fn)present,
        (Fn)callback,(Fn)set_mode,(Fn)client,(Fn)ok,(Fn)unsupported,
        (Fn)ok,(Fn)ok,(Fn)buffer,(Fn)ok,(Fn)composition,
        (Fn)ok,(Fn)ok,(Fn)ok,(Fn)unsupported,(Fn)ok,
        (Fn)ok,(Fn)ok,(Fn)ok,(Fn)ok,(Fn)unsupported,
        (Fn)ok,(Fn)enable,(Fn)validate};
    return (unsigned)op<sizeof(table)/sizeof(*table)?table[op]:NULL;
}
static int shutdown_device(Device *d) {
    running=0;
    pthread_join(thread,NULL);
    close(control); close(listener);
    if (stream>=0) close(stream);
    if (fence>=0) close(fence);
    return 0;
}
static int prop(const char *key) {
    char text[PROP_VALUE_MAX];
    return __system_property_get(key,text)>0?atoi(text):0;
}
static int start(Module *m,const char *name,Device **out) {
    static Device dev={.tag=0x48574454,.version=0x02000001,.close=shutdown_device,
                       .capabilities=capabilities,.function=function};
    U w=prop("ro.boot.redroid_width"),h=prop("ro.boot.redroid_height");
    int fps=prop("ro.boot.redroid_fps");
    dpi=prop("ro.boot.redroid_dpi");
    if (!valid(w,h) || fps<1 || fps>240 || dpi<=0 || running) return -EINVAL;
    period=1000000000/fps; mode=w<<16|h;
    listener=listen_at("/ipc/hwcomposer.sock");
    control=listen_at("/ipc/hwc-mode.sock");
    running=1;
    if (listener<0 || control<0 || pthread_create(&thread,NULL,events,NULL)) {
        running=0; close(listener); close(control); return -EIO;
    }
    dev.module=m; *out=&dev; return 0;
}
static Methods methods={start};
__attribute__((visibility("default"))) Module HMI={
    .tag=0x48574d54,.api=1,.hal=0x100,.id="hwcomposer",.name="reDroid HWC2",
    .author="scrmux",.methods=&methods};
