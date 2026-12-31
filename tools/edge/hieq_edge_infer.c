/* hieq_edge_infer_p2.c -- INT8 traffic-risk MLP on the P2 NPU2 (32x64).
 *
 * Drop-in replacement for the old V4.3 hieq_edge_infer helper:
 *   printf '<48 raw int8 feature bytes>' | ./hieq_edge_infer_p2 risk_model.bin
 *   ./hieq_edge_infer_p2 --status
 *
 * Model: 48 -> 48 (ReLU, per-channel requant) -> 4 classes (padded to 64 cols).
 * P2 NPU2 is a 32x64 INT8 GEMM array fed by 64-byte descriptors + HDMA; the
 * old MicroBlaze mailbox and V4.3 hardware requant are not used.  Both layers
 * use one descriptor each (M=32, N=64, K=48); the small integer requant and
 * ReLU are done on the PS host exactly matching train_risk_model.py.
 */
#define _GNU_SOURCE
#include "qwen3_common.h"

#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#define DEFAULT_MODEL "/home/hieq/hieq-edge/risk_model.bin"
#define NPU_ID_EXPECT 0x4E505532u
#define VPU_ID_EXPECT 0x56505531u
#define DMA_ID_EXPECT 0x48444D41u
#define MODEL_MAGIC 0x48454731u
#define MODEL_VER 1u
#define QSH 22
#define K_DIM 48
#define HIDDEN 48
#define CLASSES 4
#define NPU_BASE 0x43C20000u
#define DMA_BASE 0x43C30000u

#define PL_A     0x28020000u
#define PL_W     0x28100000u
#define PL_C     0x28400000u

/* Device layer from the current Qwen3 runtime (sw/qwen3_core_opt5.c). */
int  q3_dev_open(void *dev);
int  q3_pl_write(void *dev, uint32_t pl_addr, const void *src, uint32_t len);
int  q3_pl_read(void *dev, uint32_t pl_addr, void *dst, uint32_t len);
int  q3_npu_run_desc(void *dev, const void *desc, double timeout_s);
void q3_make_gemm_desc(void *desc, uint32_t tag, uint32_t m_pad, uint32_t k_pad,
                       uint32_t a_addr, uint32_t w_addr, uint32_t c_addr);

struct model {
    int32_t mul1[HIDDEN];
    int32_t add1[HIDDEN];
    int8_t w1[K_DIM * HIDDEN];
    int8_t w2[HIDDEN * 48];
};

struct hwreg {
    volatile uint32_t *npu;
    volatile uint32_t *dma;
};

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

static uint32_t fnv1a32(const uint8_t *p, size_t n)
{
    uint32_t h = 2166136261u;
    for (size_t i = 0; i < n; i++) {
        h ^= p[i];
        h *= 16777619u;
    }
    return h;
}

static int map_hw(struct hwreg *h, int *out_fd)
{
    int fd = open("/dev/mem", O_RDWR | O_SYNC);
    if (fd < 0)
        return -1;
    h->npu = (volatile uint32_t *)mmap(NULL, 4096, PROT_READ | PROT_WRITE,
                                       MAP_SHARED, fd, NPU_BASE);
    h->dma = (volatile uint32_t *)mmap(NULL, 4096, PROT_READ | PROT_WRITE,
                                       MAP_SHARED, fd, DMA_BASE);
    if (h->npu == MAP_FAILED || h->dma == MAP_FAILED) {
        close(fd);
        return -2;
    }
    *out_fd = fd;
    return 0;
}

static int print_status(void)
{
    struct hwreg h;
    int fd = -1;
    if (map_hw(&h, &fd) != 0) {
        printf("{\"ok\":false,\"error\":\"mmap NPU/DMA failed\"}\n");
        return 1;
    }
    uint32_t npu_id = h.npu[0x000 / 4];
    uint32_t st = h.npu[0x00C / 4];
    uint32_t err = h.npu[0x018 / 4];
    uint32_t vid = h.npu[0x800 / 4];
    uint32_t vst = h.npu[0x808 / 4];
    uint32_t did = h.dma[0x000 / 4];
    uint32_t dgs = h.dma[0x00C / 4];
    printf("{\"ok\":true,\"npu_id\":%u,\"vpu_id\":%u,\"status\":%u,\"err\":%u,"
           "\"vpu_status\":%u,\"dma_id\":%u,\"dma_gstatus\":%u}\n",
           npu_id, vid, st, err, vst, did, dgs);
    close(fd);
    return 0;
}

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

/* One 48x48 -> 64-column NPU2 GEMM: A row0 [48] int8, W [48][48] int8 padded
 * to 64 columns.  Returns row0 first 48 raw int32 accumulators. */
static int npu_gemm_48(void *dev, const struct hwreg *hw,
                       const int8_t *a48, const int8_t *w48,
                       int32_t *out48, uint32_t *cyc_out, double *ms_out)
{
    static int8_t a_tile[16384];
    static int8_t w_tile[K_DIM * 64];
    memset(a_tile, 0, sizeof(a_tile));
    /* P2 A tile: 32 rows x K, beat = 4 rows x 8 k-bytes.  Row 0 lane 0. */
    for (int j = 0; j < K_DIM / 8; j++)
        memcpy(a_tile + (size_t)j * 256u, a48 + j * 8, 8);
    memset(w_tile, 0, sizeof(w_tile));
    for (int k = 0; k < K_DIM; k++)
        for (int n = 0; n < HIDDEN; n++)
            w_tile[k * 64 + n] = w48[k * HIDDEN + n];

    int rc = q3_pl_write(dev, PL_A, a_tile, (uint32_t)sizeof(a_tile));
    if (!rc) rc = q3_pl_write(dev, PL_W, w_tile, (uint32_t)sizeof(w_tile));
    if (rc) return rc;

    q3_desc_t desc;
    q3_make_gemm_desc(&desc, 0x3000u, 32u, K_DIM, PL_A, PL_W, PL_C);
    uint32_t c0 = hw->npu[0x030 / 4];
    double t0 = now_ms();
    rc = q3_npu_run_desc(dev, &desc, 5.0);
    double t1 = now_ms();
    if (rc) return rc;
    uint32_t c1 = hw->npu[0x030 / 4];

    int32_t row0[64];
    rc = q3_pl_read(dev, PL_C, row0, (uint32_t)sizeof(row0));
    if (rc) return rc;
    for (int n = 0; n < HIDDEN; n++) out48[n] = row0[n];
    if (cyc_out) *cyc_out = c1;   /* stat_cycles = last job cycles */
    if (ms_out) *ms_out = t1 - t0;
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
        free(m);
        return 1;
    }

    int8_t x[K_DIM];
    if (fread(x, 1, K_DIM, stdin) != K_DIM) {
        printf("{\"ok\":false,\"error\":\"need 48 input bytes\"}\n");
        free(m);
        return 1;
    }

    struct hwreg hw;
    int fd = -1;
    if (map_hw(&hw, &fd) != 0) {
        printf("{\"ok\":false,\"error\":\"mmap NPU/DMA failed\"}\n");
        free(m);
        return 1;
    }
    uint32_t npu_id = hw.npu[0x000 / 4];
    if (npu_id != NPU_ID_EXPECT) {
        printf("{\"ok\":false,\"error\":\"npu id 0x%08x\"}\n", npu_id);
        close(fd); free(m);
        return 1;
    }
    void *dev = calloc(1, 4096);
    if (!dev || q3_dev_open(dev) != 0) {
        printf("{\"ok\":false,\"error\":\"open NPU device layer failed\"}\n");
        close(fd); free(dev); free(m);
        return 1;
    }

    double t0 = now_ms();
    int32_t acc1[HIDDEN];
    uint32_t cyc1 = 0, cyc2 = 0;
    double ms1 = 0.0, ms2 = 0.0;
    int rc = npu_gemm_48(dev, &hw, x, m->w1, acc1, &cyc1, &ms1);
    if (rc) {
        printf("{\"ok\":false,\"error\":\"layer0 gemm rc=%d\"}\n", rc);
        close(fd); free(dev); free(m);
        return 1;
    }
    /* Exact PS requant + ReLU matching train_risk_model.hw_forward_np. */
    int8_t hid[HIDDEN];
    for (int i = 0; i < HIDDEN; i++) {
        int64_t v = ((int64_t)acc1[i] * (int64_t)m->mul1[i] +
                     (int64_t)m->add1[i] + (1ll << (QSH - 1)));
        v >>= QSH;
        if (v < -128) v = -128;
        if (v > 127) v = 127;
        if (v < 0) v = 0;
        hid[i] = (int8_t)v;
    }

    int32_t logits64[HIDDEN];
    rc = npu_gemm_48(dev, &hw, hid, m->w2, logits64, &cyc2, &ms2);
    if (rc) {
        printf("{\"ok\":false,\"error\":\"layer1 gemm rc=%d\"}\n", rc);
        close(fd); free(dev); free(m);
        return 1;
    }
    int32_t logits[CLASSES];
    for (int c = 0; c < CLASSES; c++) logits[c] = logits64[c];
    double ms = now_ms() - t0;

    int pred = 0;
    for (int c = 1; c < CLASSES; c++)
        if (logits[c] > logits[pred]) pred = c;
    uint32_t hh = fnv1a32((const uint8_t *)hid, HIDDEN);
    uint32_t did = hw.dma[0x000 / 4];
    uint32_t dgs = hw.dma[0x00C / 4];

    printf("{\"ok\":true,\"pred\":%d,\"logits\":[%d,%d,%d,%d],\"hh\":\"%08x\","
           "\"ms\":%.2f,"
           "\"npu\":{\"cyc\":%u,\"mac\":0,\"op\":0,\"freq\":200,\"ms\":[%.3f,%.3f]},"
           "\"dma\":{\"id\":%u,\"gstatus\":%u}",
           pred, logits[0], logits[1], logits[2], logits[3], hh, ms,
           (unsigned)(cyc1 + cyc2), ms1, ms2, did, dgs);
    if (verbose) {
        printf(",\"hidden\":[");
        for (int n = 0; n < HIDDEN; n++)
            printf("%s%d", n ? "," : "", (int)hid[n]);
        printf("]");
    }
    printf("}\n");
    fflush(stdout);
    free(m);
    free(dev);
    close(fd);
    return 0;
}
