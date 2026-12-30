# Sisyphus retrieval eval baseline

- memory dir: `/Users/landon/.omo/memory`
- top_k: 5
- cases: 30（事实/偏好 20，应弃答 10）

## 指标

| 指标 | 数值 |
|---|---|
| Hit@5 | 95.00% |
| MRR | 0.8517 |
| 弃答正确率 | 100.00% |
| 禁止命中率 | 0/1 |
| 检索耗时 p50 | 142.8 ms |
| 检索耗时 p95 | 156.7 ms |

## 明细

| id | 查询 | 期望命中 | 返回 | 结果 |
|---|---|---|---|---|
| q01 | DSH 打包要固定哪个 Electron 版本 | - | mem_e27bcabbd32c, mem_649d8f03c09f, mem_1be7c1199250 | 命中 rank 1 |
| q02 | dsh-opencode-bridge 1.4.6 装不上的原因是什么 | - | mem_e27bcabbd32c, mem_ee3f79f1bdbe, mem_649d8f03c09f, ref_9b5b97cfcb55, mem_3a0f3c7b5b45 | 命中 rank 1 |
| q03 | 为什么不用 Qwen3-Embedding | - | mem_4a2606aac298, ref_83843b826e4f, ref_20cc93b6a474, mem_e9b792530625, mem_0e17ee208a12 | 命中 rank 1 |
| q04 | 记忆系统项目 GitHub 地址是什么 | - | mem_3c84fcda950b, mem_e9b792530625, mem_a146aa522fcc, mem_91b21bc600ed, mem_d048cd6b2a5d | 命中 rank 1 |
| q05 | 时区从 UTC 改成上海是什么时候改的 | - | mem_3acce3ccedeb, mem_29bb91e046dd, mem_489a260c705f, mem_2b8c179b676b, mem_1f09b368b32c | 命中 rank 1 |
| q06 | 免费 LLM 网关最后选了什么方案 | - | mem_e5956781098d, mem_5f2174b09a89, mem_abf1bbe84453, mem_c90c29f7e88c, mem_6886ec0f3a0a | 命中 rank 1 |
| q07 | 微信 bridge 僵尸进程怎么修 | - | mem_bb601aab6d4f, mem_e6b7b34e8f8b, mem_ee3f79f1bdbe, ref_da24b65ddfab, mem_e9b792530625 | 命中 rank 1 |
| q08 | 用户喜欢什么样的迭代方式 | - | mem_001c3dffa680, mem_c2d8153ad13c, ref_9b5b97cfcb55, mem_dcd8c6314ba5, mem_e9b792530625 | 命中 rank 5 |
| q09 | NVIDIA API key 怎么配置才安全 | - | mem_57435e59e485, mem_8dffe98fccf1, mem_ce57b74fa78b, mem_2fcb4cea2a07, mem_ee3f79f1bdbe | 命中 rank 3 |
| q10 | 记忆系统有个 bug 是 store 和 MOC 写同一文件 | - | mem_a7469e311c54, ref_7cb66f2e09a0, mem_3acce3ccedeb, mem_7bc239ea322e, mem_231c391bb72b | 命中 rank 1 |
| q11 | Sisyphus 自我评价是多少分 | - | mem_3c84fcda950b, mem_649d8f03c09f, mem_225b5cb6d4ea, mem_9a00b8d808d5, mem_1be7c1199250 | 未命中 |
| q12 | 软删除怎么实现才能保护原始数据 | - | mem_c0aab23f4a4c, mem_63143aa0514f, mem_29bb91e046dd, mem_225b5cb6d4ea, mem_649d8f03c09f | 命中 rank 1 |
| q13 | hooks 配置导致 ACP agent 崩溃 | - | mem_2b8c179b676b, mem_3a0f3c7b5b45, mem_e81e7013cf88, mem_a1bc47f94726, mem_0506aa8ff22e | 命中 rank 1 |
| q14 | OpenCode v2.6.6 怎么挂载 Sisyphus MCP | - | mem_1be7c1199250, mem_649d8f03c09f, mem_225b5cb6d4ea, mem_e9b792530625, mem_ee3f79f1bdbe | 命中 rank 1 |
| q15 | DSH 桌面版怎么挂载 Sisyphus MCP | - | mem_649d8f03c09f, mem_e27bcabbd32c, mem_1be7c1199250, mem_0796fa889d2f, mem_225b5cb6d4ea | 命中 rank 1 |
| q16 | 四层耐久度分层架构是什么 | - | mem_80651403f65c, mem_623aadc72d45, mem_6e0a223b1b3d, mem_0bacac9aed0d, mem_44f48cca3062 | 命中 rank 1 |
| q17 | 项目终极定位是什么 | - | mem_001c3dffa680, mem_a146aa522fcc, mem_e9b792530625, mem_6e0a223b1b3d, mem_44f48cca3062 | 命中 rank 1 |
| q18 | 记忆分类改成多 types 解决什么问题 | - | mem_e6a5f7a58e79, mem_9d263670e8d1, ref_27fd335bbf55, ref_c74d0712208e, mem_63143aa0514f | 命中 rank 1 |
| q19 | 论文 v4 用了多少篇引用 | - | mem_0e17ee208a12, mem_57435e59e485, mem_ce57b74fa78b, mem_4c3f5adc2033, mem_c2d8153ad13c | 命中 rank 1 |
| q20 | Node 版本装在哪个路径 | - | mem_e9b792530625, mem_e27bcabbd32c, mem_1be7c1199250, mem_0796fa889d2f | 命中 rank 2 |
| n01 | 量子引力波望远镜的校准参数 | - | （空） | 弃答✓ |
| n02 | 昨天火星探测器的着陆坐标 | - | （空） | 弃答✓ |
| n03 | 用户对咖啡品牌的偏好 | - | （空） | 弃答✓ |
| n04 | 区块链钱包的助记词放在哪个文件夹 | - | （空） | 弃答✓ |
| n05 | 用户的身份证号是多少 | - | （空） | 弃答✓ |
| n06 | 2027 年世界杯在哪个城市举办 | - | （空） | 弃答✓ |
| n07 | Kubernetes 集群的 etcd 备份路径 | - | （空） | 弃答✓ |
| n08 | 用户最喜欢的编程字体 | - | （空） | 弃答✓ |
| n09 | 公司内部的报销审批流程 | - | （空） | 弃答✓ |
| n10 | 圆周率第 1000 位是多少 | - | （空） | 弃答✓ |
