/* hieq_edge_infer.c -- INT8 traffic-risk MLP on the V4.3 NPU array + MicroBlaze.
 *
 * Run on the board (needs /dev/mem, i.e. root):
 *   printf '<48 raw int8 feature bytes>' | ./hieq_edge_infer risk_model.bin
 *
 * Pipeline (all orchestration goes through the QSPI-baked MB v4 mailbox):
 *   PS writes W1/W2 into the NPU W cache and the 48-byte input row into A page 0.
 *   Doorbell 1: MB programs per-channel requant table (mode=0 staging), runs
 *               HOST_GEMM K=48 on A page 0, NPU outputs int8 hidden (ReLU).
 *   PS reads hidden[48] from C and loads it into A page 1.
 *   Doorbell 2: MB sets QCTRL=0 and runs HOST_GEMM K=48 on A page 1 with W2,
 *               NPU outputs raw int32 logits (4 classes padded to 48 cols).
 * Prints one JSON line with pred/logits/NPU perf counters/MB jobs+ACK.
 */
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#define NPU_BASE 0x43C00000UL
#define MBX_BASE 0x43C10000UL
#define SLCR_BASE 0xF8000000UL
#define DEFAULT_MODEL "/home/hieq/hieq-edge/risk_model.bin"
#define NPU_ID_EXPECT 0x4E505531u
#define MB_MAGIC 0x4D420003u
#define MODEL_MAGIC 0x48454731u
#define MODEL_VER 1u
#define QSH 22
#define K_DIM 48
#define HIDDEN 48
#define CLASSES 4

/* NPU registers */
#define R_ID 0x000u
#define R_STATUS 0x008u
#define R_QCTRL 0x038u
#define R_CPOST 0x060u
#define R_W_CACHE 0x064u
#define R_W_BASE 0x05Cu
#define R_A_BANK 0x100u
#define R_A_WOFF 0x104u
#define R_A_LO 0x108u
#define R_A_HI 0x10Cu
#define R_A_PAGE 0x110u
#define R_W_K 0x114u
#define R_W_OFF 0x118u
#define R_W_LO 0x11Cu
#define R_W_HI 0x120u
#define R_C_OFF 0x124u
#define R_C_AUTO 0x12Cu
#define R_PERF_CYCLE 0x140u
#define R_PERF_MAC 0x144u
#define R_PERF_OP_LO 0x148u
#define R_PERF_OP_HI 0x14Cu

/* MB mailbox words */
#define MBX_DOORBELL 0u
#define MBX_ACK 1u
#define MBX_STATUS 10u
#define MBX_JOBS 13u
#define MBX_LAYERS 14u
#define MBX_MAGIC_W 6u
#define MBX_HEAD 8u
#define MBX_TAIL 9u
#define MBX_DESC_BASE 16u
#define MBX_LAYER_TBL 912u
#define MBX_QTBL_STAGE 928u
#define DBT_RUN 0x00010001u

static volatile uint32_t *npu;
static volatile uint32_t *mbx;
static volatile uint32_t *slcr;

static inline uint32_t nrd(uint32_t off) { return npu[off / 4]; }
static inline void nwr(uint32_t off, uint32_t v) { npu[off / 4] = v; }
static inline uint32_t mrd(unsigned i) { return mbx[i]; }
static inline void mwr(unsigned i, uint32_t v) { mbx[i] = v; }
static inline void barrier(void) { __sync_synchronize(); }

static double now_ms(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (double)t.tv_sec * 1000.0 + (double)t.tv_nsec / 1e6;
}

static uint32_t u32_le(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static int32_t i32_le(const uint8_t *p)
{
    return (int32_t)u32_le(p);
}

static uint64_t perf_op(void)
{
    uint32_t h0, h1, l;
    do {
        h0 = nrd(R_PERF_OP_HI);
        l = nrd(R_PERF_OP_LO);
        h1 = nrd(R_PERF_OP_HI);
    } while (h0 != h1);
    return ((uint64_t)h1 << 32) | (uint64_t)l;
}

struct model {
    int32_t mul1[HIDDEN];
    int32_t add1[HIDDEN];
    int8_t w1[K_DIM * HIDDEN];
    int8_t w2[HIDDEN * 48];
};

static int load_model(const char *path, struct model *m, char *err, size_t errlen)
{
    FILE *f = fopen(path, "rb");
    if (!f) {
        snprintf(err, errlen, "open model failed");
        return -1;
    }
    size_t want = 24 + HIDDEN * 4 + HIDDEN * 4 + K_DIM * HIDDEN + HIDDEN * 48;
    uint8_t *buf = (uint8_t *)malloc(want + 16);
    if (!buf) { fclose(f); snprintf(err, errlen, "oom"); return -1; }
    size_t got = fread(buf, 1, want + 8, f);
    fclose(f);
    if (got != want) {
        free(buf);
        snprintf(err, errlen, "model size mismatch got=%u want=%u",
                 (unsigned)got, (unsigned)want);
        return -1;
    }
    uint32_t magic = u32_le(buf + 0);
    uint32_t ver = u32_le(buf + 4);
    uint32_t k = u32_le(buf + 8);
    uint32_t hidden = u32_le(buf + 12);
    uint32_t classes = u32_le(buf + 16);
    uint32_t qsh = u32_le(buf + 20);
    if (magic != MODEL_MAGIC || ver != MODEL_VER || k != K_DIM ||
        hidden != HIDDEN || classes != CLASSES || qsh != QSH) {
        free(buf);
        snprintf(err, errlen, "bad model header magic=0x%08x k=%u h=%u c=%u qsh=%u",
                 magic, k, hidden, classes, qsh);
        return -1;
    }
    size_t off = 24;
    for (int i = 0; i < HIDDEN; i++) m->mul1[i] = i32_le(buf + off + i * 4);
    off += HIDDEN * 4;
    for (int i = 0; i < HIDDEN; i++) m->add1[i] = i32_le(buf + off + i * 4);
    off += HIDDEN * 4;
    memcpy(m->w1, buf + off, K_DIM * HIDDEN);
    off += K_DIM * HIDDEN;
    memcpy(m->w2, buf + off, HIDDEN * 48);
    free(buf);
    return 0;
}

static void load_wcache(const int8_t *w, uint32_t ksteps, uint32_t base)
{
    nwr(R_W_BASE, base);
    nwr(R_W_K, 0);
    nwr(R_W_OFF, 0);
    for (uint32_t k = 0; k < ksteps; k++) {
        const uint8_t *row = (const uint8_t *)(w + (size_t)k * 48u);
        for (int j = 0; j < 6; j++) {
            uint64_t v = 0;
            for (int b = 0; b < 8; b++)
                v |= (uint64_t)row[j * 8 + b] << (8 * b);
            nwr(R_W_LO, (uint32_t)v);
            nwr(R_W_HI, (uint32_t)(v >> 32));
        }
    }
    barrier();
}

static void load_a_row(uint32_t page, const int8_t *vec)
{
    nwr(R_A_BANK, 0);
    nwr(R_A_PAGE, page);
    nwr(R_A_WOFF, 0);
    for (uint32_t woff = 0; woff < K_DIM / 8; woff++) {
        uint64_t v = 0;
        for (int b = 0; b < 8; b++)
            v |= (uint64_t)(uint8_t)vec[woff * 8 + b] << (8 * b);
        nwr(R_A_LO, (uint32_t)v);
        nwr(R_A_HI, (uint32_t)(v >> 32));
    }
    barrier();
}

static void set_desc(unsigned idx, uint32_t d0, uint32_t d1, uint32_t d2,
                     uint32_t d3, uint32_t d4, uint32_t d5, uint32_t d6,
                     uint32_t d7)
{
    unsigned base = MBX_DESC_BASE + 8u * idx;
    mwr(base + 0, d0);
    mwr(base + 1, d1);
    mwr(base + 2, d2);
    mwr(base + 3, d3);
    mwr(base + 4, d4);
    mwr(base + 5, d5);
    mwr(base + 6, d6);
    mwr(base + 7, d7);
}

/* Ring one doorbell for a 2-descriptor layer (0=SET_QTBL, 1=HOST_GEMM). */
static int mb_run_layer(uint32_t layer_id, uint32_t *ack_out,
                        uint32_t *status_out, uint32_t *jobs_out)
{
    for (int i = 0; i < 2000; i++) {
        if (mrd(MBX_DOORBELL) == 0u) break;
        usleep(100);
    }
    uint32_t j0 = mrd(MBX_JOBS);
    mwr(MBX_LAYER_TBL, (0u) | (2u << 8) | ((layer_id & 0xFFFFu) << 16));
    mwr(MBX_LAYERS, 1u);
    mwr(MBX_TAIL, 2u);
    mwr(MBX_HEAD, 0u);
    mwr(MBX_ACK, 0u);
    mwr(MBX_STATUS, 0u);
    barrier();
    mwr(MBX_DOORBELL, DBT_RUN);
    barrier();
    double t0 = now_ms();
    for (;;) {
        uint32_t cmd = mrd(MBX_DOORBELL);
        uint32_t st = mrd(MBX_STATUS);
        uint32_t jobs = mrd(MBX_JOBS);
        if (cmd == 0u && jobs != j0) {
            *ack_out = mrd(MBX_ACK);
            *status_out = st;
            *jobs_out = jobs;
            return 0;
        }
        if (now_ms() - t0 > 3000.0) {
            *ack_out = mrd(MBX_ACK);
            *status_out = st;
            *jobs_out = jobs;
            return -2;
        }
        usleep(100);
    }
}

static uint32_t fnv1a32(const uint8_t *p, size_t n)
{
    uint32_t h = 2166136261u;
    for (size_t i = 0; i < n; i++) {
        h ^= p[i];
        h *= 16777619u;
    }
    return h;
}

static int map_devmem(void)
{
    int fd = open("/dev/mem", O_RDWR | O_SYNC);
    if (fd < 0) return -1;
    npu = (volatile uint32_t *)mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, NPU_BASE);
    mbx = (volatile uint32_t *)mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, MBX_BASE);
    slcr = (volatile uint32_t *)mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, SLCR_BASE);
    close(fd);
    if (npu == MAP_FAILED || mbx == MAP_FAILED || slcr == MAP_FAILED) return -2;
    return 0;
}

/* Raw NPU/MB/SLCR snapshot for the hieq telemetry agent (setuid helper). */
static int print_status(void)
{
    if (map_devmem() != 0) {
        printf("{\"ok\":false,\"error\":\"mmap NPU/MBX/SLCR failed\"}\n");
        return 1;
    }
    printf("{\"ok\":true,"
           "\"npu\":{\"id\":%u,\"status\":%u,\"k\":%u,\"kstep\":%u,\"stall\":%u,"
           "\"run\":%u,\"wc\":%u,\"perf_cycle\":%u,\"perf_mac\":%u,"
           "\"perf_op_lo\":%u,\"perf_op_hi\":%u,\"legacy_cyc\":%u,"
           "\"legacy_mac\":%u,\"legacy_op_lo\":%u,\"legacy_op_hi\":%u},"
           "\"mb\":{\"ack\":%u,\"hb\":%u,\"tel\":%u,\"prog\":%u,\"last\":%u,"
           "\"magic\":%u,\"npuid\":%u,\"head\":%u,\"tail\":%u,\"status\":%u,"
           "\"busy\":%u,\"total\":%u,\"jobs\":%u,\"layers\":%u,\"mon\":%u},"
           "\"slcr\":{\"f0\":%u,\"f1\":%u,\"thr1\":%u,\"pll\":%u,\"iopll\":%u}}\n",
           nrd(R_ID), nrd(0x008u), nrd(0x00Cu), nrd(0x014u), nrd(0x018u),
           nrd(0x034u), nrd(0x064u), nrd(R_PERF_CYCLE), nrd(R_PERF_MAC),
           nrd(R_PERF_OP_LO), nrd(R_PERF_OP_HI), nrd(0x028u), nrd(0x024u),
           nrd(0x01Cu), nrd(0x020u),
           mrd(1u), mrd(2u), mrd(3u), mrd(4u), mrd(5u), mrd(6u), mrd(7u),
           mrd(8u), mrd(9u), mrd(10u), mrd(11u), mrd(12u), mrd(13u),
           mrd(14u), mrd(15u),
           slcr[0x170u / 4], slcr[0x180u / 4], slcr[0x188u / 4],
           slcr[0x10Cu / 4], slcr[0x108u / 4]);
    fflush(stdout);
    return 0;
}

int main(int argc, char **argv)
{
    if (argc > 1 && strcmp(argv[1], "--status") == 0)
        return print_status();
    const char *model_path = (argc > 1) ? argv[1] : DEFAULT_MODEL;
    if (strncmp(model_path, "/home/hieq/", 11) != 0) {
        printf("{\"ok\":false,\"error\":\"model path must be under /home/hieq/\"}\n");
        return 1;
    }
    int verbose = (argc > 2 && strcmp(argv[2], "--verbose") == 0);
    char err[160] = {0};

    struct model *m = (struct model *)malloc(sizeof(*m));
    if (!m) { printf("{\"ok\":false,\"error\":\"oom\"}\n"); return 1; }
    if (load_model(model_path, m, err, sizeof(err)) != 0) {
        printf("{\"ok\":false,\"error\":\"%s\"}\n", err);
        return 1;
    }

    int8_t x[K_DIM];
    size_t got = fread(x, 1, K_DIM, stdin);
    if (got != K_DIM) {
        printf("{\"ok\":false,\"error\":\"need 48 input bytes\"}\n");
        return 1;
    }

    if (map_devmem() != 0) {
        printf("{\"ok\":false,\"error\":\"mmap NPU/MBX/SLCR failed\"}\n");
        return 1;
    }
    uint32_t npu_id = nrd(R_ID);
    if (npu_id != NPU_ID_EXPECT) {
        printf("{\"ok\":false,\"error\":\"npu id 0x%08x\"}\n", npu_id);
        return 1;
    }
    uint32_t mb_magic = mrd(MBX_MAGIC_W);
    if (mb_magic != MB_MAGIC) {
        printf("{\"ok\":false,\"error\":\"mb magic 0x%08x\"}\n", mb_magic);
        return 1;
    }
    for (int i = 0; i < 5000; i++) {
        if ((nrd(R_STATUS) & 1u) == 0u) break;
        usleep(100);
    }

    double t0 = now_ms();

    /* PS preload: W1 at step 0 (48 steps), W2 at step 48 (48 steps). */
    load_wcache(m->w1, K_DIM, 0u);
    load_wcache(m->w2, HIDDEN, K_DIM);

    /* Input row -> A page 0. */
    load_a_row(0u, x);

    /* Descriptor set 0..1: SET_QTBL(mode=0 per-channel) + HOST_GEMM(page0,wbase0). */
    for (unsigned n = 0; n < HIDDEN; n++) {
        mwr(MBX_QTBL_STAGE + 2u * n, (uint32_t)m->mul1[n]);
        mwr(MBX_QTBL_STAGE + 2u * n + 1u, (uint32_t)m->add1[n]);
    }
    set_desc(0, 3u, 3u, 0u, 0u /* copy staging */, 0u, 0u, 0u, 0u);
    set_desc(1, 4u, 0u, 0u, K_DIM, 0u, 0u, 0u, 0u);
    barrier();

    uint64_t cyc0 = nrd(R_PERF_CYCLE);
    uint32_t mac0 = nrd(R_PERF_MAC);
    uint64_t op0 = perf_op();
    uint32_t jobs_before = mrd(MBX_JOBS);

    uint32_t ack = 0, st = 0, jobs = 0;
    int rc = mb_run_layer(0u, &ack, &st, &jobs);
    if (rc != 0 || st != 5u || ack != 0x600D0000u) {
        printf("{\"ok\":false,\"error\":\"mb layer0 rc=%d st=0x%08x ack=0x%08x\"}\n",
               rc, st, ack);
        return 1;
    }

    /* Read hidden int8 (ReLU requant output) from row 0, columns 0..47. */
    int8_t h[HIDDEN];
    nwr(R_C_OFF, 0u);
    barrier();
    for (int n = 0; n < HIDDEN; n++) {
        int32_t v = (int32_t)nrd(R_C_AUTO);
        if (v < -128) v = -128;
        if (v > 127) v = 127;
        h[n] = (int8_t)v;
    }

    /* Hidden row -> A page 1. */
    load_a_row(1u, h);

    /* Descriptor set: SET_QTBL(qctrl=0 scalar zeros) + HOST_GEMM(page1,wbase48). */
    set_desc(0, 3u, 0u, 0u, 1u /* scalar */, 0u, 0u, 0u, 0u);
    set_desc(1, 4u, 0u, 0u, K_DIM, 1u, HIDDEN, 0u, 0u);
    barrier();

    rc = mb_run_layer(1u, &ack, &st, &jobs);
    if (rc != 0 || st != 5u || ack != 0x600D0001u) {
        printf("{\"ok\":false,\"error\":\"mb layer1 rc=%d st=0x%08x ack=0x%08x jobs=%u\"}\n",
               rc, st, ack, jobs);
        return 1;
    }

    /* Read raw int32 logits from row 0, columns 0..3. */
    int32_t logits[CLASSES];
    nwr(R_C_OFF, 0u);
    barrier();
    for (int c = 0; c < CLASSES; c++)
        logits[c] = (int32_t)nrd(R_C_AUTO);

    uint64_t cyc1 = nrd(R_PERF_CYCLE);
    uint32_t mac1 = nrd(R_PERF_MAC);
    uint64_t op1 = perf_op();
    double ms = now_ms() - t0;

    int pred = 0;
    for (int c = 1; c < CLASSES; c++)
        if (logits[c] > logits[pred]) pred = c;
    uint32_t hh = fnv1a32((const uint8_t *)h, HIDDEN);

    printf("{\"ok\":true,\"pred\":%d,\"logits\":[%d,%d,%d,%d],\"hh\":\"%08x\","
           "\"ms\":%.2f,\"npu\":{\"cyc\":%llu,\"mac\":%llu,\"op\":%llu},"
           "\"mb\":{\"jobs\":%u,\"new\":%u,\"ack\":\"0x%08x\",\"st\":%u}",
           pred, logits[0], logits[1], logits[2], logits[3], hh, ms,
           (unsigned long long)(cyc1 - cyc0),
           (unsigned long long)(mac1 - mac0),
           (unsigned long long)(op1 - op0),
           jobs, jobs - jobs_before, ack, st);
    if (verbose) {
        printf(",\"hidden\":[");
        for (int n = 0; n < HIDDEN; n++) printf("%s%d", n ? "," : "", (int)h[n]);
        printf("]");
    }
    printf("}\n");
    fflush(stdout);
    free(m);
    return 0;
}
