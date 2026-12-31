# HiEQ 边缘流量/风险异常监测（P2：NPU2 32×64 + HDMA）

模型：`48 → 48 (ReLU + per-channel INT8 requant) → 4` 的 INT8 MLP，权重与
量化参数仍在 `risk_model.bin` / `risk_model_meta.json`，输入特征由
`risk_features.py` 生成（48 字节，每个字节 0..127）。

## P2 移植说明

旧版 V4.3 helper 依赖 64×48 阵列和 MicroBlaze mailbox；P2 已改为
**NPU2 32×64 INT8 GEMM + HDMA**，不再有 MicroBlaze。`hieq_edge_infer.c`
（P2 版）直接走当前 Qwen3 运行时的设备层：

- 两层 GEMM 各提交 1 个 64B descriptor（M=32, N=64, K=48），权重搬运到
  PL 暂存区，A 只使用 row 0（其余 31 行为 padding）；
- 第一层读回 int32 累加器，在 PS 上用模型里的 `mul1/add1` 做
  `(acc*mul + add + 2^21) >> 22`、ReLU、clamp 到 int8；
- 第二层再跑一次 GEMM，读回前 4 列 int32 logits 并 argmax；
- 保留 `--status`（给遥测/fastfetch 用），输出 NPU2/VPU1/HDMA 身份与状态；
- 二进制仍是 root 所有 + setuid，服务用户 `hieq` 可调用；model 路径限制在
  `/home/hieq/` 下。

## 实测

- 12/12 `risk_selftest.json` 向量全部 **hidden / logits / pred 逐位一致**；
- 单次推理约 **0.19 ms**（两层 NPU 各约 0.010–0.015 ms，其余为描述符/HDMA
  搬运与 host 处理），NPU 忙周期约 1900 cycles；
- 以 `hieq` 用户调用 setuid helper（`--status`、推理、watch.py 的
  `run_infer/infer_record`）均通过；
- `hieq-edge-watch` / `hieq-telemetry` 服务仍保持 **inactive/disabled**，
  未启动后台服务。

## 运行

```bash
printf '<48 raw int8 bytes>' | /usr/local/bin/hieq_edge_infer \
  /home/hieq/hieq-edge/risk_model.bin [--verbose]
/usr/local/bin/hieq_edge_infer --status
```
