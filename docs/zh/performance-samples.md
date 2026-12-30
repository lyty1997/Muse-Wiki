<!--
SPDX-FileCopyrightText: 2026 lyty1997
SPDX-License-Identifier: AGPL-3.0-or-later
-->

# 性能复核样本

与[性能复核](performance-review.md)配套。以下为本地合成负载的脱敏样本，按相同输入和执行顺序合并数组。
base 对应 `1e7ae56`，new 是各轮确认的候选。中间试验见各节。ms 为各次墙钟毫秒数，
其余带 ms 后缀的字段同用毫秒。selects 含 SELECT 和 WITH 入口，connections 是新连接数。
vm_k 是每千条 SQLite 虚拟机指令触发一次的回调次数，小于一次时为零。peak_bytes 为 tracemalloc
测得的字节数。提交、文件同步和进程 CPU 时间与墙钟可能重叠。未采样字段省略。

## 门禁

同一套 5,613 个用例，两个逻辑 CPU。seconds 为墙钟秒数，rss_mib 为进程树 RSS 求和的采样峰值，含共享页重复计数。

```jsonl
{"run":"frozen","test":"4","exit":0,"seconds":256.78,"rss_mib":3005}
{"run":"frozen","test":"2","exit":0,"seconds":484.24,"rss_mib":2248}
{"run":"frozen","test":"serial","exit":0,"seconds":814.09,"rss_mib":1525}
{"run":"frozen","test":"4/repeat","exit":0,"seconds":249.09,"rss_mib":2963}
```

后续核验顺序依赖的 5,683 项对照有一次失败，不能用于计算提速。另取四个完整安装成功用例，
记录复用只读产物前后 pytest 的用时。此处旧构造已使用两个目标共用的清单校验结果。

```jsonl
{"run":"before_auth_restore","test":"4","exit":0,"seconds":240.28,"rss_mib":3031,"failed":0}
{"run":"before_auth_restore","test":"serial","exit":1,"seconds":872.99,"rss_mib":1572,"failed":4}
{"run":"staging_before","test":"4_cases","builds":3,"seconds":[67.25,69.06]}
{"run":"staging_after","test":"4_cases","builds":2,"seconds":[48.29,48.00]}
```

修复误用鉴权后，5,697 项复跑。两轮各 5,680 通过，跳过的 17 项一致，未发生失败。
本轮其他 CPU 也有资料库实验，共用磁盘。仅用于验证顺序依赖。

```jsonl
{"run":"auth_restored","test":"serial","exit":0,"seconds":922.65,"rss_mib":1582}
{"run":"auth_restored","test":"4","exit":0,"seconds":353.30,"rss_mib":3132}
```

5,740 项，停止其他测试后在同一双核上依次运行两次。

```jsonl
{"run":"atomic_ready","test":"4","exit":0,"seconds":297.23,"rss_mib":2953,"passed":5716,"skipped":24,"failed":0,"errors":0}
{"run":"atomic_ready","test":"serial","exit":0,"seconds":803.53,"rss_mib":1542,"passed":5716,"skipped":24,"failed":0,"errors":0}
```

15 种恢复故障的对照。单独核对错误类型和代码，计时轮未跟踪异常。
seconds 为 pytest 的报告时间，含本次样本准备和复制。

```jsonl
{"run":"before_reuse","test":"no_publish","passed":15,"seconds":[55.56,49.89],"prepared_per_run":15}
{"run":"after_reuse","test":"no_publish","passed":15,"seconds":[4.54,4.83],"prepared_per_run":1}
{"run":"reverse_312","test":"restore_proof","passed":20,"same_failure_codes":15,"distinct_regular_files":237}
{"run":"reverse_311","test":"restore_proof","passed":20,"same_failure_codes":15,"distinct_regular_files":237}
```

加入成功恢复对照后的 5,741 条 JUnit 记录。两轮使用相同的 3.12 环境和同一对逻辑 CPU。
seconds 从启动到进程退出，pytest_seconds 为 pytest 自报耗时。

```jsonl
{"run":"finished","test":"serial","exit":0,"seconds":779.10,"pytest_seconds":775.25,"rss_mib":1523,"passed":5717,"skipped":24,"failed":0,"errors":0}
{"run":"finished","test":"4","exit":0,"seconds":297.89,"pytest_seconds":296.07,"rss_mib":3011,"passed":5717,"skipped":24,"failed":0,"errors":0}
```

ESLint 和三个 OCR 文件分别固定两核。rss_kib 来自 GNU time 的最大常驻内存。
张量试验用单线程，混合 token 取 `random.Random(245).randrange(1024)` 的连续输出，
四项循环取下标除以 4 的余数，单项循环取 52。三组输入各自按旧、新、新、旧、旧、新执行。

```jsonl
{"run":"base","test":"eslint","seconds":[51.00,47.21,49.57],"rss_kib":[1520556,1450984,1554004]}
{"run":"new","test":"eslint","seconds":[46.44,46.73,51.33],"rss_kib":[1514056,1517236,1536424]}
{"run":"probe","test":"eslint_project_service","seconds":[48.50],"rss_kib":[1592780]}
{"run":"probe","test":"eslint_2","seconds":[50.06],"rss_kib":[2873464]}
{"run":"probe","test":"eslint_4","seconds":[65.80],"rss_kib":[3749256]}
{"run":"new","test":"eslint_config_verify","seconds":[44.90],"rss_kib":[1552104]}
{"run":"base","test":"ocr_collect","items":26,"seconds":[10.98,11.36,10.70],"rss_kib":[1053008,1052524,1052908]}
{"run":"new","test":"ocr_collect","items":28,"seconds":[1.44,1.61,1.35],"rss_kib":[101552,101324,101468]}
{"run":"base","test":"ngram_mixed","ms":[219.529,218.817,218.243],"clones":0}
{"run":"new","test":"ngram_mixed","ms":[30.992,31.188,30.910],"clones":0}
{"run":"base","test":"ngram_period4","ms":[422.235,425.251,413.261],"clones":8170}
{"run":"new","test":"ngram_period4","ms":[268.514,268.176,253.351],"clones":8170}
{"run":"base","test":"ngram_same","ms":[441.793,446.621,442.437],"clones":8173}
{"run":"new","test":"ngram_same","ms":[330.287,334.096,335.627],"clones":8173}
{"run":"base","test":"ngram_tuple_mixed","ms":[167.997,165.872,169.718],"clones":0}
{"run":"new","test":"ngram_tuple_mixed","ms":[30.718,30.757,31.256],"clones":0}
{"run":"base","test":"ngram_tuple_period4","ms":[371.21,367.995,368.968],"clones":8170}
{"run":"new","test":"ngram_tuple_period4","ms":[251.124,256.647,252.306],"clones":8170}
{"run":"base","test":"ngram_tuple_same","ms":[385.363,384.401,401.399],"clones":8173}
{"run":"new","test":"ngram_tuple_same","ms":[321.594,319.658,326.436],"clones":8173}
{"run":"base","test":"nodeids","cases":22,"longest":1048726,"characters":1052809}
{"run":"new","test":"nodeids","cases":22,"longest":122,"characters":1986}
{"run":"before_short_ids","test":"pytest_312","cases":5740,"junit_bytes":1854309,"skipped":24,"failed":0}
{"run":"after_short_ids","test":"pytest_312","cases":5740,"junit_bytes":802928,"skipped":24,"failed":0}
{"run":"before_atomic_markers","test":"pytest_311","cases":5740,"seconds":336.88,"skipped":36,"failed":1}
{"run":"before_atomic_markers","test":"delay_350ms","failed_311":3,"failed_312":3}
{"run":"after_atomic_markers","test":"delay_350ms","passed_311":3,"passed_312":3}
{"run":"after_atomic_markers","test":"signal_stress_311","workers":4,"passed":[7,7,7],"seconds":[7.05,7.04,7.21]}
{"run":"after_atomic_markers","test":"signal_stress_312","workers":4,"passed":[7,7,7],"seconds":[7.87,7.09,6.87]}
```

### 本地并行门禁

以下各轮可用 48 个逻辑 CPU，Python 3.12 使用 pytest 9.1.1 和 xdist 3.8.0。每轮顺序执行，
同一运行内按配置并行。workers 为 pytest 工作进程数，1 表示不启用分发。jobs 为外层并行组数，
vitest 是设置过的 Web 工作进程上限。processes 和 rss_mib 是每约 0.2 秒采样的进程树
进程数峰值及 RSS 合计峰值，二者未必同时发生，RSS 含共享页重复计数。load_start 和
load_end 为启动和结束时系统的一分钟平均负载。total、skips 按 pytest 的 JUnit 报告计数。

- local_previous 的 base4 使用本地并行改造前的完整入口并显式指定 4 进程。
  base8、base16 是只运行 pytest 的对照。
- local_groups 只对 pytest 的分发分组做实验。s 为拆出 6 项，d 为拆出 4 项和 2 项，
  w 为拆出 26 项 wheel 验证。数字为工作进程数。各次保留完整的 5,741 个用例名。
- local_scale 在实际拆文件后执行完整门禁。gateA 和 gateB 是自动上限仍为 24 时的两次
  默认运行，其余显式指定并行度。增加 6 个门禁测试，同时核对移动文件的 26 项用例名。
- local_diagrams 单独计时，workers 为按文档编译的并行上限，auto 为最终脚本的自动值。

```jsonl
{"run":"local_previous","test":"base4","workers":4,"jobs":1,"seconds":301.79,"rss_mib":7425,"processes":51,"load_start":24.35,"load_end":31.36,"total":5741,"skips":24,"exit":0}
{"run":"local_previous","test":"base8","workers":8,"seconds":139.57,"rss_mib":4450,"processes":17,"load_start":31.36,"load_end":38.82,"total":5741,"skips":24,"exit":0}
{"run":"local_previous","test":"base16","workers":16,"seconds":132.98,"rss_mib":7079,"processes":26,"load_start":37.79,"load_end":30.02,"total":5741,"skips":24,"exit":0}
{"run":"local_groups","test":"s16","workers":16,"seconds":127.58,"rss_mib":7110,"processes":26,"load_start":27.94,"load_end":28.26,"total":5741,"skips":24,"exit":0}
{"run":"local_groups","test":"d16","workers":16,"seconds":108.04,"rss_mib":7069,"processes":27,"load_start":28.26,"load_end":32,"total":5741,"skips":24,"exit":0}
{"run":"local_groups","test":"d24","workers":24,"seconds":118.1,"rss_mib":9668,"processes":38,"load_start":31.2,"load_end":31.67,"total":5741,"skips":24,"exit":0}
{"run":"local_groups","test":"d12","workers":12,"seconds":119.32,"rss_mib":5732,"processes":21,"load_start":30.73,"load_end":25.06,"total":5741,"skips":24,"exit":0}
{"run":"local_groups","test":"w16","workers":16,"seconds":93.65,"rss_mib":7063,"processes":28,"load_start":23.5,"load_end":34.88,"total":5741,"skips":24,"exit":0}
{"run":"local_groups","test":"w20","workers":20,"seconds":88.44,"rss_mib":8309,"processes":34,"load_start":34.88,"load_end":28.72,"total":5741,"skips":24,"exit":0}
{"run":"local_groups","test":"w24","workers":24,"seconds":81.97,"rss_mib":9423,"processes":38,"load_start":27.31,"load_end":30.86,"total":5741,"skips":24,"exit":0}
{"run":"local_groups","test":"w12","workers":12,"seconds":94.63,"rss_mib":5747,"processes":24,"load_start":29.59,"load_end":24.17,"total":5741,"skips":24,"exit":0}
{"run":"local_scale","test":"gateA","workers":24,"jobs":4,"vitest":8,"seconds":87.8,"rss_mib":11308,"processes":45,"load_start":14.71,"load_end":30.48,"total":5747,"skips":24,"exit":0}
{"run":"local_scale","test":"gate32","workers":32,"jobs":4,"vitest":8,"seconds":82.64,"rss_mib":13816,"processes":53,"load_start":28.84,"load_end":30.88,"total":5747,"skips":24,"exit":0}
{"run":"local_scale","test":"gate16","workers":16,"jobs":4,"vitest":8,"seconds":90.68,"rss_mib":8657,"processes":38,"load_start":29.29,"load_end":27.86,"total":5747,"skips":24,"exit":0}
{"run":"local_scale","test":"gateB","workers":24,"jobs":4,"vitest":8,"seconds":86.76,"rss_mib":11318,"processes":45,"load_start":27.86,"load_end":31.32,"total":5747,"skips":24,"exit":0}
{"run":"local_scale","test":"gate32B","workers":32,"jobs":4,"vitest":8,"seconds":81.68,"rss_mib":13762,"processes":53,"load_start":26.45,"load_end":34.41,"total":5747,"skips":24,"exit":0}
{"run":"local_scale","test":"gate40","workers":40,"jobs":4,"vitest":4,"seconds":90.31,"rss_mib":15863,"processes":59,"load_start":34.41,"load_end":41.28,"total":5747,"skips":24,"exit":0}
{"run":"local_scale","test":"gate24C","workers":24,"jobs":4,"vitest":8,"seconds":85.32,"rss_mib":11232,"processes":45,"load_start":41.28,"load_end":33.16,"total":5747,"skips":24,"exit":0}
{"run":"local_scale","test":"gate32C","workers":32,"jobs":4,"vitest":8,"seconds":84.87,"rss_mib":13785,"processes":54,"load_start":31.55,"load_end":32.18,"total":5747,"skips":24,"exit":0}
{"run":"local_scale","test":"gate16B","workers":16,"jobs":4,"vitest":8,"seconds":85.9,"rss_mib":8717,"processes":36,"load_start":32.18,"load_end":26.94,"total":5747,"skips":24,"exit":0}
{"run":"local_diagrams","test":"1","workers":1,"seconds":43.59,"docs":13,"images":23}
{"run":"local_diagrams","test":"2","workers":2,"seconds":23.64,"docs":13,"images":23}
{"run":"local_diagrams","test":"4","workers":4,"seconds":14.82,"docs":13,"images":23}
{"run":"local_diagrams","test":"8","workers":8,"seconds":10.73,"docs":13,"images":23}
{"run":"local_diagrams","test":"auto","workers":8,"seconds":10.42,"docs":13,"images":23}
```

local_final 为确定上限后的同一份源码。gateDefault、gateFinal、gateDefault3 是 3 次默认运行，
gate4Local、gateSerial 为显式指定进程数。gateCi 是本机运行完整 CI 路由，compat311 只运行
Python 3.11 的 pytest。末尾按 24、16、默认、16、24 的顺序交替复跑，F 和 R 分别为去程与回程。

```jsonl
{"run":"local_final","test":"gateDefault","workers":32,"jobs":4,"vitest":8,"seconds":87.53,"rss_mib":13869,"processes":53,"load_start":19.01,"load_end":31.49,"total":5747,"skips":24,"exit":0}
{"run":"local_final","test":"gate4Local","workers":4,"jobs":4,"vitest":8,"seconds":196.79,"rss_mib":4098,"processes":21,"load_start":31.49,"load_end":20.42,"total":5747,"skips":24,"exit":0}
{"run":"local_final","test":"gateSerial","workers":1,"jobs":1,"vitest":8,"seconds":798.66,"rss_mib":1887,"processes":13,"load_start":20.42,"load_end":16.79,"total":5747,"skips":24,"exit":0}
{"run":"local_final","test":"gateCi","workers":4,"jobs":1,"seconds":274.39,"rss_mib":7351,"processes":51,"load_start":17.05,"load_end":30.91,"total":5747,"skips":24,"exit":0}
{"run":"local_final","test":"gateFinal","workers":32,"jobs":4,"vitest":8,"seconds":94.6,"rss_mib":13752,"processes":53,"load_start":30.84,"load_end":43.01,"total":5747,"skips":24,"exit":0}
{"run":"local_final","test":"compat311","workers":4,"seconds":214.43,"rss_mib":2489,"processes":11,"load_start":41.4,"load_end":21.99,"total":5747,"skips":36,"exit":0}
{"run":"local_final","test":"gate24F","workers":24,"jobs":4,"vitest":8,"seconds":86.49,"rss_mib":11346,"processes":46,"load_start":21.96,"load_end":43.19,"total":5747,"skips":24,"exit":0}
{"run":"local_final","test":"gate16F","workers":16,"jobs":4,"vitest":8,"seconds":100.16,"rss_mib":8715,"processes":40,"load_start":43.19,"load_end":42.9,"total":5747,"skips":24,"exit":0}
{"run":"local_final","test":"gateDefault3","workers":32,"jobs":4,"vitest":8,"seconds":89.81,"rss_mib":13899,"processes":53,"load_start":39.38,"load_end":43.76,"total":5747,"skips":24,"exit":0}
{"run":"local_final","test":"gate16R","workers":16,"jobs":4,"vitest":8,"seconds":108.16,"rss_mib":8797,"processes":38,"load_start":40.19,"load_end":39.07,"total":5747,"skips":24,"exit":0}
{"run":"local_final","test":"gate24R","workers":24,"jobs":4,"vitest":8,"seconds":116.29,"rss_mib":11226,"processes":48,"load_start":39.07,"load_end":40.55,"total":5747,"skips":24,"exit":0}
```

## 处理链

每页 32 行。merge_only 为纯合并，其他组包含处理和写入。sha256 对应纯合并预览或成稿与带锚预览的合成摘要。

```jsonl
{"run":"base","pages":100,"lines":32,"overlap":0,"merge_only":true,"ms":[49.48,49.07,48.61,48.08,48.48],"sha256":"a961710f961399df9599e71ed41cf696698bfc287637b9b5ed1e89fce571243d"}
{"run":"base","pages":200,"lines":32,"overlap":0,"merge_only":true,"ms":[183.22,182.94,184.92,184.09,183.15],"sha256":"02511123b7aa51e7b0b66a2cddeb1f4c185635ed3abc0169ae444877da3dbd1a"}
{"run":"base","pages":400,"lines":32,"overlap":0,"merge_only":true,"ms":[715.41,707.61,712.18,724.92,730.7],"sha256":"716b29deb5a6a9932c01f90e0855797caee7982df458849f0e8c559876ffef9c"}
{"run":"new","pages":100,"lines":32,"overlap":0,"merge_only":true,"ms":[8.56,7.86,7.75,7.76,7.72],"sha256":"a961710f961399df9599e71ed41cf696698bfc287637b9b5ed1e89fce571243d"}
{"run":"new","pages":200,"lines":32,"overlap":0,"merge_only":true,"ms":[15.96,15.81,16.05,15.87,16.02],"sha256":"02511123b7aa51e7b0b66a2cddeb1f4c185635ed3abc0169ae444877da3dbd1a"}
{"run":"new","pages":400,"lines":32,"overlap":0,"merge_only":true,"ms":[32.52,31.54,32.01,32.41,32.66],"sha256":"716b29deb5a6a9932c01f90e0855797caee7982df458849f0e8c559876ffef9c"}
{"run":"base","pages":100,"lines":32,"overlap":4,"merge_only":true,"ms":[78.07,77.86,77.82,78.36,78.61],"sha256":"ae2e4dc3c067ad24e1f25ee0848934f3417f084980c1001522e2cbe6cd3bc94f"}
{"run":"base","pages":200,"lines":32,"overlap":4,"merge_only":true,"ms":[270.25,265.47,265.21,262.99,262.82],"sha256":"9c84187cd9639e940edb1d4bc3599c9043945d548f9d72d7327ff6f50fe72634"}
{"run":"base","pages":400,"lines":32,"overlap":4,"merge_only":true,"ms":[946.48,944.29,940.69,958.89,945.4],"sha256":"31ccfb585ddd788fd4786ea9e1bf44d1d564b81e2b6fc0d141a670c1e8deaea6"}
{"run":"new","pages":100,"lines":32,"overlap":4,"merge_only":true,"ms":[32.13,31.09,31.07,30.88,31.07],"sha256":"ae2e4dc3c067ad24e1f25ee0848934f3417f084980c1001522e2cbe6cd3bc94f"}
{"run":"new","pages":200,"lines":32,"overlap":4,"merge_only":true,"ms":[62.13,63.13,61.81,62.22,62.17],"sha256":"9c84187cd9639e940edb1d4bc3599c9043945d548f9d72d7327ff6f50fe72634"}
{"run":"new","pages":400,"lines":32,"overlap":4,"merge_only":true,"ms":[125.31,124.19,124.26,125.36,126.06],"sha256":"31ccfb585ddd788fd4786ea9e1bf44d1d564b81e2b6fc0d141a670c1e8deaea6"}
{"run":"base","pages":4,"lines":32,"overlap":0,"merge_only":false,"cpu_ms":[29.85,21.41,34.09,25.25,28.61,19.44,31.33,22.81],"fsync_ms":[89.78,48.09,50.6,42.89,45.85,41.28,74.22,67.42],"ms":[120.11,70.27,85.14,68.88,75.85,61.82,106.2,91.07],"sha256":"ccbea0a9cc5029ce13c6a460c15b9f603edb3dff90c92fe6700baf692d169ecc"}
{"run":"base","pages":40,"lines":32,"overlap":0,"merge_only":false,"cpu_ms":[165.39,161.64,169.5,168.12,166.39,163.7,166.49,162.97],"fsync_ms":[405.03,426.26,434.02,399.81,440.56,458.55,620.08,563.21],"ms":[573.47,591.46,605.97,570.7,608.36,624.95,789.05,729.17],"sha256":"a94f495681f544824f8253fa62c08221368adad3534eae780977be609ddb8ae6"}
{"run":"base","pages":80,"lines":32,"overlap":0,"merge_only":false,"cpu_ms":[326.81,333.04,345.05,330.16,344.92,349.95,410.04,440.41],"fsync_ms":[863.92,881.22,810.55,778.34,913.81,912.53,1310.88,924.12],"ms":[1197.84,1219.36,1161.16,1115.22,1263.72,1267.95,1727.03,1347.25],"sha256":"381d494210e931447a8de6ae2c1c141760893ecf1325db468e577c3591de8195"}
{"run":"base","pages":160,"lines":32,"overlap":0,"merge_only":false,"cpu_ms":[840.57,846.61,838.06,725.69,820.42,710.43,1088.83,962.81],"fsync_ms":[1626.67,1702.89,1661.54,1585.68,1745.51,1710.29,1752.62,1726.42],"ms":[2478.21,2521.78,2510.77,2325.73,2577.55,2433.17,2796.17,2647.88],"sha256":"0cf191043b6ca2fd6eac91aa47741baded013d082da7225628fca2467c1c8158"}
{"run":"base","pages":40,"lines":32,"overlap":4,"merge_only":false,"cpu_ms":[172.81,173.04,183.73,185.89,178.53,168.94,191.33,167.28],"fsync_ms":[412.08,409.44,442.47,394,429.44,379.56,894.95,643.89],"ms":[588.24,586.37,629.81,578.94,611.42,551.55,1088.94,814.31],"sha256":"d1a6e0fca5bdc5a173545d87cf5f7fb47bf97795d1f9dfd3ca17761d0a434ae1"}
{"run":"base","pages":80,"lines":32,"overlap":4,"merge_only":false,"cpu_ms":[362.91,352.84,467.1,404.5,367.62,369.17,361.21,370.37],"fsync_ms":[777.21,838.37,815.88,800.37,859.5,847.33,1409.01,1099.04],"ms":[1146.51,1196.52,1265.82,1192.65,1232.91,1221.94,1776.11,1475.49],"sha256":"d1df2cc5cda58027813aba9507b3bd850e9c0bf26a661e0b52173c89fd158a7b"}
{"run":"new","pages":4,"lines":32,"overlap":0,"merge_only":false,"cpu_ms":[27.2,17.83,26.24,21.02,26.56,18.79,27.59,16.15],"fsync_ms":[46.27,38.61,45.98,42.44,56.89,46.39,49.35,41.67],"ms":[74.2,57.31,72.76,64.18,84.04,66.44,77.41,58.61],"sha256":"ccbea0a9cc5029ce13c6a460c15b9f603edb3dff90c92fe6700baf692d169ecc"}
{"run":"new","pages":40,"lines":32,"overlap":0,"merge_only":false,"cpu_ms":[129.48,133.23,130.43,136.43,172.4,155.85,113.96,112.94],"fsync_ms":[381.68,405.59,433.36,416.29,416.47,416.17,390.77,404.77],"ms":[513.96,542.54,565.49,543.84,583.92,565.4,507.45,520.53],"sha256":"a94f495681f544824f8253fa62c08221368adad3534eae780977be609ddb8ae6"}
{"run":"new","pages":80,"lines":32,"overlap":0,"merge_only":false,"cpu_ms":[283.23,303.46,284.02,304.9,308.56,319.93,299.39,325.3],"fsync_ms":[866.63,836.33,840.96,839.81,834.82,880.71,842.55,821.7],"ms":[1140.16,1122.82,1110.42,1127.25,1131.71,1186.73,1126.7,1129.34],"sha256":"381d494210e931447a8de6ae2c1c141760893ecf1325db468e577c3591de8195"}
{"run":"new","pages":160,"lines":32,"overlap":0,"merge_only":false,"cpu_ms":[646.97,663.15,627.18,654.13,727.55,723.32,755.12,817.59],"fsync_ms":[1691.32,1677.82,1624.06,1697.13,1721.09,1790.06,1859.15,2090.68],"ms":[2304.3,2302.14,2220.46,2313.06,2435.6,2483.05,2580.35,2884.16],"sha256":"0cf191043b6ca2fd6eac91aa47741baded013d082da7225628fca2467c1c8158"}
{"run":"new","pages":40,"lines":32,"overlap":4,"merge_only":false,"cpu_ms":[146.8,136.7,143.09,132.22,149.58,145.86,174.85,139.27],"fsync_ms":[399.36,426.16,473.82,433.88,725.49,625.18,647.89,639.86],"ms":[549.78,566.31,620.37,569.65,878.94,774.88,828.12,781.75],"sha256":"d1a6e0fca5bdc5a173545d87cf5f7fb47bf97795d1f9dfd3ca17761d0a434ae1"}
{"run":"new","pages":80,"lines":32,"overlap":4,"merge_only":false,"cpu_ms":[260.87,259.82,262.7,265.07,299.98,300.22,290.23,318.21],"fsync_ms":[869.14,889.62,862.14,827.18,1236.26,988.75,1246.52,1204.58],"ms":[1136.47,1156.25,1131.54,1098.93,1535.03,1276.3,1542.77,1517.37],"sha256":"d1df2cc5cda58027813aba9507b3bd850e9c0bf26a661e0b52173c89fd158a7b"}
```

独立复测把两个解释器都限制在同一双核，保留实际文件同步。按旧、新、新、旧依次启动，
每次两份回放，40 页执行 6 轮，160 页执行 2 轮。non_sync_ms 是每次墙钟减去该次
同步累计时间的观察值。同步和其他工作可重叠，不能将差额视为 CPU 用时。

```jsonl
{"run":"base","pages":40,"overlap":4,"sha256":"d1a6e0fca5bdc5a173545d87cf5f7fb47bf97795d1f9dfd3ca17761d0a434ae1","ms":[874.4,1190.23,1161.59,1064.39,816.84,1436.51,1043.52,1104.46,1066.06,1232.22,1001.91,1199.36,1706.99,1913.4,1129.03,1377.79,1286.75,1408.59,1579.24,1308.86,1294.8,1170.57,1650.21,1646.87],"fsync_ms":[657.76,1004.35,874.58,719.59,523.35,1123.68,732.38,782.94,826.03,963.86,636.9,856.69,1396.99,1546.97,820.8,1011.09,998.12,1068.53,1224.96,988.52,949.32,870.59,1353.09,1300.49],"cpu_ms":[195.95,177.53,235.08,206.45,200.19,202.11,207.87,210.47,185.53,183.33,226.34,221.37,200.11,223.49,192.81,218.2,216.34,225.57,222.77,202.01,207.92,200.02,210.55,217.2],"non_sync_ms":[216.64,185.88,287.01,344.8,293.49,312.83,311.14,321.52,240.03,268.36,365.01,342.67,310,366.43,308.23,366.7,288.63,340.06,354.28,320.34,345.48,299.98,297.12,346.38]}
{"run":"new","pages":40,"overlap":4,"sha256":"d1a6e0fca5bdc5a173545d87cf5f7fb47bf97795d1f9dfd3ca17761d0a434ae1","ms":[1368.44,981.77,789.75,960.01,921.86,1122.96,918.13,963.58,1019.5,1062.61,1163.22,908.13,1165.36,1125.63,1118,888.38,967.8,1065.05,1132.74,997.43,1070.46,1304.24,1151,1200.29],"fsync_ms":[1139.35,781.11,651.92,805.92,729.04,897.49,721.08,756.79,743.16,864.86,988.58,729.97,1005.01,926.75,833.84,628.91,685.56,808.73,946.56,830.45,865.61,1014.86,892.56,930.58],"cpu_ms":[203.46,180.2,136.16,142.45,138.34,155.98,149.05,147.84,171.19,147.76,141.8,140.59,144.27,149.69,188.35,157.59,182.4,176.83,144.68,140.23,169.32,194.94,164.24,180.05],"non_sync_ms":[229.09,200.66,137.83,154.09,192.82,225.47,197.05,206.79,276.34,197.75,174.64,178.16,160.35,198.88,284.16,259.47,282.24,256.32,186.18,166.98,204.85,289.38,258.44,269.71]}
{"run":"base","pages":160,"overlap":0,"sha256":"0cf191043b6ca2fd6eac91aa47741baded013d082da7225628fca2467c1c8158","ms":[4720.21,4982.75,5719.81,6261.18,5236.56,5086.68,4584.18,5298.37],"fsync_ms":[3322.51,3398.88,4739.81,5112.41,4264.22,4009.81,3434.64,4056.46],"cpu_ms":[859.06,950.16,905.31,1053.36,866.27,1011.59,1010.63,1090.74],"non_sync_ms":[1397.7,1583.87,980,1148.77,972.34,1076.87,1149.54,1241.91]}
{"run":"new","pages":160,"overlap":0,"sha256":"0cf191043b6ca2fd6eac91aa47741baded013d082da7225628fca2467c1c8158","ms":[4738.75,4645.99,5514.98,5997.04,5376.22,4659.91,4654.46,4695.53],"fsync_ms":[3885.77,3976.04,4828.42,5275.78,4658.56,4029.22,3806.6,3939.26],"cpu_ms":[642.43,649.76,663.92,609.16,685.77,589.14,789.7,782.75],"non_sync_ms":[852.98,669.95,686.56,721.26,717.66,630.69,847.86,756.27]}
```

## 任务查询与重启

列表每页 20 项。indexed 是调整 SQL 和索引后的首轮，batch 是批量加载初版。new 包括单次往返取行，重启样本包括损坏行隔离。history 的数字为单任务分册数。

```jsonl
{"run":"base","operation":"list_None_1","tasks":2500,"ms":[6.551,6.573,6.405],"selects":2,"vm_k":332}
{"run":"base","operation":"list_None_125","tasks":2500,"ms":[8.079,7.869,7.997],"selects":2,"vm_k":330}
{"run":"base","operation":"list_completed_1","tasks":2500,"ms":[17.435,17.331,17.508],"selects":2,"vm_k":604}
{"run":"base","operation":"list_completed_125","tasks":2500,"ms":[18.904,18.933,19.119],"selects":2,"vm_k":614}
{"run":"base","operation":"writer_wait","tasks":2500,"ms":[17.283,17.345,17.675]}
{"run":"base","operation":"references","tasks":2500,"ms":[261.346,256.847,256.644],"selects":32,"vm_k":7961}
{"run":"base","operation":"targets","tasks":2500,"ms":[270.744,256.448,259.283],"selects":28,"vm_k":7961}
{"run":"base","operation":"list_None_1","tasks":5000,"ms":[12.262,12.285,12.483],"selects":2,"vm_k":665}
{"run":"base","operation":"list_None_250","tasks":5000,"ms":[16.119,15.846,16.369],"selects":2,"vm_k":660}
{"run":"base","operation":"list_completed_1","tasks":5000,"ms":[35.831,35.609,35.611],"selects":2,"vm_k":1210}
{"run":"base","operation":"list_completed_250","tasks":5000,"ms":[39.321,39.782,39.87],"selects":2,"vm_k":1230}
{"run":"base","operation":"writer_wait","tasks":5000,"ms":[36.111,36.155,36.827]}
{"run":"base","operation":"references","tasks":5000,"ms":[1014.502,995.019,993.257],"selects":58,"vm_k":31786}
{"run":"base","operation":"targets","tasks":5000,"ms":[984.387,999.509,1011.219],"selects":54,"vm_k":31785}
{"run":"base","operation":"list_None_1","tasks":10000,"ms":[24.541,24.38,24.303],"selects":2,"vm_k":1330}
{"run":"base","operation":"list_None_500","tasks":10000,"ms":[32.519,32.207,32.428],"selects":2,"vm_k":1320}
{"run":"base","operation":"list_completed_1","tasks":10000,"ms":[70.559,70.366,70.874],"selects":2,"vm_k":2420}
{"run":"base","operation":"list_completed_500","tasks":10000,"ms":[77.705,77.388,76.98],"selects":2,"vm_k":2460}
{"run":"base","operation":"writer_wait","tasks":10000,"ms":[70.435,71.012,70.846]}
{"run":"base","operation":"references","tasks":10000,"ms":[3892.75,3937.948,3941.641],"selects":108,"vm_k":124572}
{"run":"base","operation":"targets","tasks":10000,"ms":[3977.926,3985.987,3921.693],"selects":104,"vm_k":124572}
{"run":"base","operation":"history_0","tasks":1000,"ms":[1944.835,1927.645,1922.365],"selects":3010,"vm_k":279}
{"run":"base","operation":"history_0","tasks":2000,"ms":[3885.814,3989.026,3939.863],"selects":6020,"vm_k":1003}
{"run":"base","operation":"history_0","tasks":4000,"ms":[7862.064,7574.996,7546.85],"selects":12040,"vm_k":3786}
{"run":"base","operation":"history_2","tasks":100,"ms":[626.575,497.538,531.788],"selects":302,"vm_k":11}
{"run":"indexed","operation":"list_None_1","tasks":10000,"ms":[1.151,1.102,1.229],"selects":2,"vm_k":1}
{"run":"indexed","operation":"list_None_500","tasks":10000,"ms":[1.424,1.479,1.491],"selects":2,"vm_k":31}
{"run":"indexed","operation":"list_completed_1","tasks":10000,"ms":[1.665,1.664,1.616],"selects":2,"vm_k":31}
{"run":"indexed","operation":"list_completed_500","tasks":10000,"ms":[2.068,2.124,2.108],"selects":2,"vm_k":71}
{"run":"indexed","operation":"writer_wait","tasks":10000,"ms":[1.623,1.535,1.69]}
{"run":"indexed","operation":"references","tasks":10000,"ms":[11.776,11.891,11.731],"selects":1,"vm_k":50}
{"run":"indexed","operation":"targets","tasks":10000,"ms":[11.537,11.346,11.722],"selects":1,"vm_k":40}
{"run":"new","operation":"list_None_1","tasks":2500,"ms":[0.498,0.478,0.472],"selects":2,"vm_k":1}
{"run":"new","operation":"list_None_125","tasks":2500,"ms":[0.657,0.561,0.569],"selects":2,"vm_k":8}
{"run":"new","operation":"list_completed_1","tasks":2500,"ms":[0.619,0.583,0.676],"selects":2,"vm_k":8}
{"run":"new","operation":"list_completed_125","tasks":2500,"ms":[0.701,0.694,0.785],"selects":2,"vm_k":18}
{"run":"new","operation":"writer_wait","tasks":2500,"ms":[0.644,0.785,0.412]}
{"run":"new","operation":"references","tasks":2500,"ms":[2.619,2.581,2.583],"selects":1,"vm_k":12}
{"run":"new","operation":"targets","tasks":2500,"ms":[2.894,2.824,2.856],"selects":1,"vm_k":10}
{"run":"new","operation":"list_None_1","tasks":5000,"ms":[0.693,0.639,0.587],"selects":2,"vm_k":1}
{"run":"new","operation":"list_None_250","tasks":5000,"ms":[0.8,1.03,0.865],"selects":2,"vm_k":16}
{"run":"new","operation":"list_completed_1","tasks":5000,"ms":[1.062,1.046,1.043],"selects":2,"vm_k":16}
{"run":"new","operation":"list_completed_250","tasks":5000,"ms":[1.365,1.401,1.344],"selects":2,"vm_k":36}
{"run":"new","operation":"writer_wait","tasks":5000,"ms":[1.054,1.168,0.968]}
{"run":"new","operation":"references","tasks":5000,"ms":[8.694,8.006,7.793],"selects":1,"vm_k":25}
{"run":"new","operation":"targets","tasks":5000,"ms":[6.755,6.856,7.366],"selects":1,"vm_k":20}
{"run":"new","operation":"list_None_1","tasks":10000,"ms":[0.571,0.626,0.485],"selects":2,"vm_k":1}
{"run":"new","operation":"list_None_500","tasks":10000,"ms":[0.806,0.806,0.822],"selects":2,"vm_k":31}
{"run":"new","operation":"list_completed_1","tasks":10000,"ms":[0.962,0.951,0.937],"selects":2,"vm_k":31}
{"run":"new","operation":"list_completed_500","tasks":10000,"ms":[1.429,1.376,1.425],"selects":2,"vm_k":71}
{"run":"new","operation":"writer_wait","tasks":10000,"ms":[1.022,1.023,1.176]}
{"run":"new","operation":"references","tasks":10000,"ms":[12.165,11.947,11.498],"selects":1,"vm_k":50}
{"run":"new","operation":"targets","tasks":10000,"ms":[11.453,11.707,11.488],"selects":1,"vm_k":40}
{"run":"batch","operation":"history_0","tasks":1000,"ms":[33.969,19.678,20.198],"selects":15,"vm_k":65}
{"run":"batch","operation":"history_0","tasks":2000,"ms":[37.271,53.18,37.765],"selects":30,"vm_k":131}
{"run":"batch","operation":"history_0","tasks":4000,"ms":[96.704,105.725,83.374],"selects":60,"vm_k":264}
{"run":"batch","operation":"history_2","tasks":100,"ms":[315.074,382.638,341.426],"selects":3,"vm_k":8}
{"run":"new","operation":"history_0","tasks":1000,"ms":[47.038,30.416,25.452,24.41,24.541],"selects":15,"vm_k":91}
{"run":"new","operation":"history_0","tasks":2000,"ms":[52.31,52.793,52.813,68.08,52.456],"selects":30,"vm_k":184}
{"run":"new","operation":"history_0","tasks":4000,"ms":[101.628,122.273,101.587,129.724,160.426],"selects":60,"vm_k":369}
{"run":"new","operation":"history_2","tasks":100,"ms":[375.653,348.672,346.11,345.106,347.041],"selects":3,"vm_k":11}
```

## 上传与任务清理

projected 只改目录查询。new 的上传路径解析进工作线程。cold 为仅在库中的持有人，watch 仅复用规范目录判断，随后增加按批预取。other_ms 是逐次扣除提交后取中位数。

```jsonl
{"run":"base","operation":"uploads","tasks":2500,"ms":[690.499,656.009,579.189],"max_stall_ms":[113.273,108.291,73.874]}
{"run":"base","operation":"uploads","tasks":5000,"ms":[1417.717,1385.015,1426.554],"max_stall_ms":[158.006,145.023,145.704]}
{"run":"base","operation":"uploads","tasks":10000,"ms":[4238.51,4051.227,4156.691],"max_stall_ms":[344.081,294.731,377.454]}
{"run":"projected","operation":"uploads","tasks":2500,"ms":[458.201,420.539,332.987],"max_stall_ms":[119.28,105.021,90.463]}
{"run":"projected","operation":"uploads","tasks":5000,"ms":[629.169,618.824,608.992],"max_stall_ms":[157.57,146.727,144.857]}
{"run":"projected","operation":"uploads","tasks":10000,"ms":[1287.151,1241.195,1296.928],"max_stall_ms":[355.798,298.404,350.894]}
{"run":"new","operation":"uploads","tasks":2500,"ms":[411.059,324.439,320.1],"max_stall_ms":[1.548,1.401,1.78]}
{"run":"new","operation":"uploads","tasks":5000,"ms":[706.351,643.146,657.634],"max_stall_ms":[1.754,3.458,1.448]}
{"run":"new","operation":"uploads","tasks":10000,"ms":[1308.5,1274.556,1268.711],"max_stall_ms":[1.697,1.376,2.047]}
{"run":"base","operation":"cleanup","tasks":100,"ms":[3197.394,2857.957,2524.537],"selects":102,"version_checks":0,"prefix_resolutions":5050,"commit_ms":[1687.741,1532.831,1336.009],"other_ms":1325.126}
{"run":"base","operation":"cleanup","tasks":200,"ms":[7925.238,10174.74,9205.133],"selects":204,"version_checks":0,"prefix_resolutions":20100,"commit_ms":[3330.807,5508.813,4745.421],"other_ms":4594.431}
{"run":"base","operation":"cleanup","tasks":400,"ms":[24215.199,25672.938,24193.345],"selects":406,"version_checks":0,"prefix_resolutions":80200,"commit_ms":[6646.086,7714.88,7149.585],"other_ms":17569.112}
{"run":"new","operation":"cleanup","tasks":100,"ms":[2389.752,1848.254,1913.249],"selects":2,"version_checks":102,"prefix_resolutions":200,"commit_ms":[2157.141,1652.341,1681.044],"other_ms":232.204}
{"run":"new","operation":"cleanup","tasks":200,"ms":[4395.779,3965.733,2963.485],"selects":2,"version_checks":202,"prefix_resolutions":400,"commit_ms":[3956.576,3488.282,2545.951],"other_ms":439.203}
{"run":"new","operation":"cleanup","tasks":400,"ms":[6695.154,6772.115,6572.441],"selects":2,"version_checks":402,"prefix_resolutions":800,"commit_ms":[5847.382,5897.653,5714.947],"other_ms":857.495}
{"run":"base","operation":"cleanup_cold","tasks":100,"ms":[3371.666,2742.244,2878.266],"selects":302,"version_checks":0,"prefix_resolutions":5050,"commit_ms":[1931.767,1077.722,1331.717],"other_ms":1546.549}
{"run":"base","operation":"cleanup_cold","tasks":200,"ms":[7165.285,7271.708,7525.518],"selects":604,"version_checks":0,"prefix_resolutions":20100,"commit_ms":[2428.281,2377.36,2732.091],"other_ms":4793.427}
{"run":"watch","operation":"cleanup_cold","tasks":100,"ms":[1283.264,1328.678,1786.285],"selects":202,"version_checks":102,"prefix_resolutions":200,"commit_ms":[929.651,1008.55,1413.111],"other_ms":353.613}
{"run":"watch","operation":"cleanup_cold","tasks":200,"ms":[4922.333,3182.28,3233.197],"selects":402,"version_checks":202,"prefix_resolutions":400,"commit_ms":[4214.741,2454.085,2493.712],"other_ms":728.195}
{"run":"new","operation":"cleanup_cold","tasks":100,"ms":[1114.082,1198.964,1568.304],"selects":3,"version_checks":102,"prefix_resolutions":200,"commit_ms":[885.489,985.773,1246.243],"other_ms":228.593}
{"run":"new","operation":"cleanup_cold","tasks":200,"ms":[2889.128,2363.22,2458.417],"selects":3,"version_checks":202,"prefix_resolutions":400,"commit_ms":[2436.703,1925.988,2005.048],"other_ms":452.425}
```

## 级联、备份与恢复预检

plan 是在旧版验证入口叠加短材料、块、长覆盖索引的对照。ordered 按顺序查询，stream 逐单元计算，new 还含其他查询索引。seed_units 仅为合成登记，backup 和 restore_check 各次只有一个计时样本。

```jsonl
{"run":"base","operation":"chain","count":500,"ms":[18.914,18.996,18.966],"selects":1,"connections":1,"vm_k":920}
{"run":"base","operation":"chain","count":1000,"ms":[87.667,66.056,66.75],"selects":1,"connections":1,"vm_k":3591}
{"run":"base","operation":"chain","count":2000,"ms":[252.143,253.758,254.166],"selects":1,"connections":1,"vm_k":14183}
{"run":"base","operation":"seed_units","count":250,"ms":[271.425]}
{"run":"base","operation":"backup","count":250,"ms":[666.318],"database_bytes":2404352}
{"run":"base","operation":"verify","count":250,"ms":[212.986,321.952,211.173],"selects":2535,"connections":1,"vm_k":3601,"peak_bytes":9292399}
{"run":"base","operation":"restore_check","count":250,"ms":[782.095]}
{"run":"base","operation":"seed_units","count":500,"ms":[242.891]}
{"run":"base","operation":"backup","count":500,"ms":[1168.577],"database_bytes":4489216}
{"run":"base","operation":"verify","count":500,"ms":[721.815,725.621,729.485],"selects":5035,"connections":1,"vm_k":13831,"peak_bytes":18597167}
{"run":"base","operation":"restore_check","count":500,"ms":[1707.273]}
{"run":"base","operation":"seed_units","count":1000,"ms":[571.249]}
{"run":"base","operation":"backup","count":1000,"ms":[3709.857],"database_bytes":8695808}
{"run":"base","operation":"verify","count":1000,"ms":[3263.626,3241.763,3299.658],"selects":10035,"connections":1,"vm_k":54165,"peak_bytes":37204543}
{"run":"base","operation":"restore_check","count":1000,"ms":[6588.075]}
{"run":"plan","operation":"short","count":1000,"ms":[2987.981,3155.238,3114.732],"selects":10035,"connections":1,"vm_k":54172}
{"run":"plan","operation":"also_blocks","count":1000,"ms":[1309.693,1171.206,1301.994],"selects":10035,"connections":1,"vm_k":14237}
{"run":"plan","operation":"also_covering","count":1000,"ms":[678.791,798.244,804.88],"selects":10035,"connections":1,"vm_k":1254}
{"run":"ordered","operation":"verify","count":250,"ms":[129.956,145.68,119.314],"selects":38,"connections":1,"vm_k":285,"peak_bytes":9306241}
{"run":"ordered","operation":"verify","count":500,"ms":[274.122,276.958,264.936],"selects":38,"connections":1,"vm_k":571,"peak_bytes":18601816}
{"run":"ordered","operation":"verify","count":1000,"ms":[592.299,664.085,636.521],"selects":38,"connections":1,"vm_k":1146,"peak_bytes":37194043}
{"run":"stream","operation":"verify","count":250,"ms":[121.225,120.91,121.567],"selects":38,"connections":1,"vm_k":285,"peak_bytes":70131}
{"run":"stream","operation":"verify","count":500,"ms":[240.861,241.927,241.416],"selects":38,"connections":1,"vm_k":571,"peak_bytes":70096}
{"run":"stream","operation":"verify","count":1000,"ms":[480.239,477.608,480.078],"selects":38,"connections":1,"vm_k":1146,"peak_bytes":70401}
{"run":"new","operation":"chain","count":500,"ms":[6.613,6.285,6.112],"selects":1,"connections":1,"vm_k":52}
{"run":"new","operation":"chain","count":1000,"ms":[11.135,10.952,10.559],"selects":1,"connections":1,"vm_k":104}
{"run":"new","operation":"chain","count":2000,"ms":[21.575,20.62,17.701],"selects":1,"connections":1,"vm_k":208}
{"run":"new","operation":"seed_units","count":250,"ms":[183.76]}
{"run":"new","operation":"backup","count":250,"ms":[506.71],"database_bytes":2445312}
{"run":"new","operation":"verify","count":250,"ms":[123.189,122.433,122.091],"selects":38,"connections":1,"vm_k":286,"peak_bytes":71776}
{"run":"new","operation":"restore_check","count":250,"ms":[513.105]}
{"run":"new","operation":"seed_units","count":500,"ms":[248.937]}
{"run":"new","operation":"backup","count":500,"ms":[679.52],"database_bytes":4595712}
{"run":"new","operation":"verify","count":500,"ms":[245.241,244.418,246.375],"selects":38,"connections":1,"vm_k":573,"peak_bytes":70190}
{"run":"new","operation":"restore_check","count":500,"ms":[942.743]}
{"run":"new","operation":"seed_units","count":1000,"ms":[449.802]}
{"run":"new","operation":"backup","count":1000,"ms":[950.129],"database_bytes":8851456}
{"run":"new","operation":"verify","count":1000,"ms":[484.156,481.964,485.064],"selects":38,"connections":1,"vm_k":1150,"peak_bytes":70307}
{"run":"new","operation":"restore_check","count":1000,"ms":[1238.814]}
```

## 作业、授权、来源与阅读

jobs 是逐次增补作业索引，grants 是额外授权索引的同库对照。reschedule 在事务中回滚，claim 是实际认领。block_page 每次最多 25 块。

```jsonl
{"run":"base","operation":"entries_2_pages","count":20000,"ms":[59.928,70.038,61.044],"selects":107,"connections":2,"vm_k":1102}
{"run":"base","operation":"entries_read_only","count":20000,"ms":[4.236,4.17,4.173],"selects":7,"connections":1,"vm_k":160}
{"run":"base","operation":"reschedule_100","count":40000,"ms":[826.84,851.422,832.179],"selects":0,"connections":1,"vm_k":24092}
{"run":"base","operation":"claim","count":40000,"ms":[123.799,123.452,122.73],"selects":2,"connections":1,"vm_k":800}
{"run":"base","operation":"block_first","count":40000,"ms":[11.151,11.178,11.105],"selects":7,"connections":2,"vm_k":240}
{"run":"base","operation":"block_last","count":40000,"ms":[11.248,10.91,10.879],"selects":7,"connections":2,"vm_k":240}
{"run":"base","operation":"block_missing","count":40000,"ms":[9.99,10.095,9.934],"selects":4,"connections":1,"vm_k":240}
{"run":"base","operation":"block_page","count":40000,"ms":[38.895,54.926,51.52],"selects":37,"connections":5,"vm_k":0}
{"run":"jobs","operation":"original-schedule","count":40000,"ms":[820.148,824.152,831.327],"selects":0,"connections":1,"vm_k":24092}
{"run":"jobs","operation":"original-claim","count":40000,"ms":[121.164,122.058,135.764],"selects":2,"connections":1,"vm_k":800}
{"run":"jobs","operation":"schedule-schedule","count":40000,"ms":[58.748,53.991,46.869],"selects":0,"connections":1,"vm_k":34}
{"run":"jobs","operation":"schedule-claim","count":40000,"ms":[128.878,131.105,129.032],"selects":2,"connections":1,"vm_k":800}
{"run":"jobs","operation":"waiting-schedule","count":40000,"ms":[68.485,56.715,55.943],"selects":0,"connections":1,"vm_k":38}
{"run":"jobs","operation":"waiting-claim","count":40000,"ms":[34.979,27.033,32.991],"selects":2,"connections":1,"vm_k":120}
{"run":"jobs","operation":"lease-schedule","count":40000,"ms":[49.107,47.597,44.215],"selects":0,"connections":1,"vm_k":41}
{"run":"jobs","operation":"lease-claim","count":40000,"ms":[24.99,27.941,20.014],"selects":2,"connections":1,"vm_k":0}
{"run":"grants","operation":"revoke-100","count":20000,"ms":[102.869,102.512,100.409],"selects":0,"connections":1,"vm_k":6001}
{"run":"grants","operation":"indexed-100","count":20000,"ms":[0.582,0.643,0.585],"selects":0,"connections":1,"vm_k":1}
{"run":"new","operation":"entries_2_pages","count":20000,"ms":[63.002,87.964,49.932],"selects":11,"connections":2,"vm_k":2}
{"run":"new","operation":"entries_read_only","count":20000,"ms":[0.941,0.922,0.933],"selects":4,"connections":1,"vm_k":0}
{"run":"new","operation":"reschedule_100","count":40000,"ms":[45.043,46.873,56.023],"selects":0,"connections":1,"vm_k":41}
{"run":"new","operation":"claim","count":40000,"ms":[24.044,26.203,21.657],"selects":2,"connections":1,"vm_k":0}
{"run":"new","operation":"block_first","count":40000,"ms":[1.26,1.216,1.183],"selects":6,"connections":1,"vm_k":0}
{"run":"new","operation":"block_last","count":40000,"ms":[1.196,1.202,1.192],"selects":6,"connections":1,"vm_k":0}
{"run":"new","operation":"block_missing","count":40000,"ms":[0.883,0.897,0.868],"selects":4,"connections":1,"vm_k":0}
{"run":"new","operation":"block_page","count":40000,"ms":[36.886,27.659,19.082],"selects":6,"connections":1,"vm_k":0}
```

## 暂存与录入

first 为部分索引首轮。commit_sweep 在 commit 内，不能叠加。collections_compare 记录单条、字典和参数表核对方式。

```jsonl
{"run":"base","operation":"stages_5_groups","count":20000,"ms":[119.382,118.821,118.846],"selects":10,"connections":5,"vm_k":2400}
{"run":"base","operation":"preparing_restart","count":20000,"ms":[2.419,2.397,2.46],"selects":1,"connections":1,"vm_k":60}
{"run":"base","operation":"closed_sweep","count":20000,"ms":[8.542,8.512,8.741],"selects":5,"connections":4,"vm_k":220}
{"run":"base","operation":"stages_5_groups","count":40000,"ms":[277.27,277.855,278.74],"selects":10,"connections":5,"vm_k":4800}
{"run":"base","operation":"preparing_restart","count":40000,"ms":[4.269,4.213,4.236],"selects":1,"connections":1,"vm_k":120}
{"run":"base","operation":"closed_sweep","count":40000,"ms":[15.584,15.063,15.127],"selects":5,"connections":4,"vm_k":440}
{"run":"first","operation":"stages_5_groups","count":20000,"ms":[4.912,5.001,4.89],"selects":10,"connections":5,"vm_k":0}
{"run":"first","operation":"preparing_restart","count":20000,"ms":[3.555,3.572,3.536],"selects":1,"connections":1,"vm_k":60}
{"run":"first","operation":"closed_sweep","count":20000,"ms":[5.142,5.257,5.246],"selects":5,"connections":4,"vm_k":60}
{"run":"first","operation":"stages_5_groups","count":40000,"ms":[4.929,4.824,4.89],"selects":10,"connections":5,"vm_k":0}
{"run":"first","operation":"preparing_restart","count":40000,"ms":[5.052,4.998,4.991],"selects":1,"connections":1,"vm_k":120}
{"run":"first","operation":"closed_sweep","count":40000,"ms":[6.648,6.66,6.639],"selects":5,"connections":4,"vm_k":120}
{"run":"new","operation":"stages_5_groups","count":20000,"ms":[4.989,4.9,4.908],"selects":10,"connections":5,"vm_k":0}
{"run":"new","operation":"preparing_restart","count":20000,"ms":[0.47,0.528,0.466],"selects":1,"connections":1,"vm_k":0}
{"run":"new","operation":"closed_sweep","count":20000,"ms":[2.116,2.122,2.08],"selects":5,"connections":4,"vm_k":0}
{"run":"new","operation":"stages_5_groups","count":40000,"ms":[4.987,4.968,4.943],"selects":10,"connections":5,"vm_k":0}
{"run":"new","operation":"preparing_restart","count":40000,"ms":[0.53,0.48,0.525],"selects":1,"connections":1,"vm_k":0}
{"run":"new","operation":"closed_sweep","count":40000,"ms":[2.083,2.087,2.085],"selects":5,"connections":4,"vm_k":0}
{"run":"base","operation":"publish","count":1,"ms":[33.833,41.772,30.754],"units":1,"selects":5,"connections":4}
{"run":"base","operation":"commit","count":1,"ms":[67.039,77.184,70.097],"units":1,"selects":12,"connections":7}
{"run":"base","operation":"commit_sweep","count":1,"ms":[40.488,41.63,23.815],"units":1}
{"run":"base","operation":"publish","count":100,"ms":[169.178,170.834,189.062],"units":100,"selects":203,"connections":202}
{"run":"base","operation":"commit","count":100,"ms":[143.15,169.769,149.2],"units":100,"selects":111,"connections":106}
{"run":"base","operation":"commit_sweep","count":100,"ms":[36.162,43.964,38.729],"units":100}
{"run":"base","operation":"publish","count":500,"ms":[819.439,707.729,693.985],"units":500,"selects":1003,"connections":1002}
{"run":"base","operation":"commit","count":500,"ms":[406.891,510.103,440.82],"units":500,"selects":511,"connections":506}
{"run":"base","operation":"commit_sweep","count":500,"ms":[20.249,21.636,30.357],"units":500}
{"run":"new","operation":"publish","count":1,"ms":[47.777,43.161,48.537],"units":1,"selects":4,"connections":3}
{"run":"new","operation":"commit","count":1,"ms":[85.529,93.862,81.196],"units":1,"selects":8,"connections":3}
{"run":"new","operation":"commit_sweep","count":1,"ms":[47.066,49.816,45.584],"units":1}
{"run":"new","operation":"publish","count":100,"ms":[67.401,59.521,63.155],"units":100,"selects":4,"connections":3}
{"run":"new","operation":"commit","count":100,"ms":[105.752,91.786,88.469],"units":100,"selects":8,"connections":3}
{"run":"new","operation":"commit_sweep","count":100,"ms":[47.521,37.432,30.293],"units":100}
{"run":"new","operation":"publish","count":500,"ms":[226.84,173.907,219.142],"units":500,"selects":6,"connections":4}
{"run":"new","operation":"commit","count":500,"ms":[209.922,217.224,247.98],"units":500,"selects":9,"connections":3}
{"run":"new","operation":"commit_sweep","count":500,"ms":[38.107,40.504,40.505],"units":500}
{"run":"base","operation":"collections_compare","count":1,"ms":[1.157,1.123,1.143,1.135,1.121,1.135,1.168],"selects":4,"connections":1,"vm_k":0}
{"run":"base","operation":"collections_compare","count":256,"ms":[1.799,1.805,1.842,1.795,1.806,1.805,1.752],"selects":259,"connections":1,"vm_k":5}
{"run":"base","operation":"collections_compare","count":2000,"ms":[6.627,6.627,6.6,6.554,6.654,6.502,6.613],"selects":2003,"connections":1,"vm_k":44}
{"run":"dict","operation":"collections_compare","count":1,"ms":[1.676,1.663,1.701,1.628,1.653,1.669,1.634],"selects":4,"connections":1,"vm_k":0}
{"run":"dict","operation":"collections_compare","count":256,"ms":[2.6,2.222,1.855,2.64,1.971,1.819,1.847],"selects":4,"connections":1,"vm_k":4}
{"run":"dict","operation":"collections_compare","count":2000,"ms":[8.413,8.374,8.443,8.706,8.471,8.647,8.52],"selects":11,"connections":1,"vm_k":31}
{"run":"new","operation":"collections_compare","count":1,"ms":[1.228,1.214,1.218,1.248,1.18,1.19,1.227],"selects":4,"connections":1,"vm_k":0}
{"run":"new","operation":"collections_compare","count":256,"ms":[1.778,1.762,1.712,1.759,1.778,1.778,1.702],"selects":4,"connections":1,"vm_k":4}
{"run":"new","operation":"collections_compare","count":2000,"ms":[5.141,5.394,5.377,5.208,5.088,4.87,3.813],"selects":11,"connections":1,"vm_k":35}
```

## 删源与占用已有十万对象的资料库

同一条件共四组，每组三次。remove_500 的 count 表示无关材料数。put_breakdown 是与 put 分开的计时。commit 含 sweep。

```jsonl
{"run":"base","operation":"remove_500","count":0,"ms":[283.51,290.797,256.117,190.444,175.851,198.645,328.357,243.762,230.765,229.004,229.935,210.98],"cpu_ms":[51.782,50.946,51.754,47.926,47.854,48.689,52.233,53.504,54.836,54.775,74.21,50.735],"commit_ms":[189.865,195.863,158.832,119.788,107.428,120.84,232.156,154.906,135.686,137.256,127.627,126.614],"fsync_ms":[46.793,48.934,50.121,27.409,25.135,34.002,47.864,40.864,45.844,42.333,35.098,38.282]}
{"run":"base","operation":"remove_500","count":10000,"ms":[1432.646,1421.707,1445.897,1360.33,1316.387,1327.84,2051.838,1417.321,1401.502,1396.384,1409.881,1424.729],"cpu_ms":[1284.075,1256.3,1237.013,1145.147,1163.696,1163.898,1452.984,1264.935,1246.515,1234.349,1250.449,1262.838],"commit_ms":[80.073,92.944,131.416,111.293,86.9,85.772,226.148,89.803,98.886,88.172,83.987,92.97],"fsync_ms":[25.629,23.084,36.298,38.691,26.068,46.567,65.789,23.803,27.572,27.405,26.202,21.017]}
{"run":"base","operation":"collect","count":100000,"ms":[204.17,207.255,196.78,197.265,195.708,196.939,202.188,195.815,198.657,199.88,195.293,194.172],"selects":2,"connections":2,"vm_k":1800}
{"run":"base","operation":"put","count":100000,"ms":[88.742,87.94,128.025,103.967,95.648,77.918,147.603,140.262,130.708,71.96,74.113,64.989],"selects":2,"connections":3,"vm_k":300}
{"run":"base","operation":"put_breakdown","count":100000,"ms":[146.407,98.375,120.051,96.792,71.741,70.978,126.018,141.668,148.775,67.823,67.586,71.925],"cpu_ms":[13.793,15.157,19.614,12.696,13.027,12.904,16.086,19.46,18.941,14.642,16.41,17.781],"commit_ms":[110.169,66.682,72.16,69.484,50.066,46.37,86.073,101.214,107.653,46.23,43.758,46.708],"fsync_ms":[24.278,18.849,31.459,16.097,10.141,13.174,26.335,24.555,25.18,9.042,9.52,9.68]}
{"run":"base","operation":"publish","count":100000,"ms":[30.747,55.858,39.834,18.997,24.016,18.28,26.946,30.853,30.016,26.865,22.035,31.018],"units":1,"selects":5,"connections":4}
{"run":"base","operation":"commit","count":100000,"ms":[241.717,251.129,261.422,236.265,239.559,275.037,253.774,254.148,242.936,242.637,252.906,235.852],"units":1,"selects":12,"connections":7}
{"run":"base","operation":"commit_sweep","count":100000,"ms":[213.021,217.923,221.629,215.021,220.362,248.852,220.878,218.798,212.958,221.377,224.73,217.086],"units":1}
{"run":"new","operation":"remove_500","count":0,"ms":[208.485,251.654,163.309,214.351,206.577,165.601,139.554,161.638,139.561,151.112,157.627,171.397],"cpu_ms":[26.479,30.421,25.804,25.982,26.121,26.096,34.376,37.985,26.42,33.942,35.675,34.744],"commit_ms":[143.801,179.488,115.534,154.497,144.424,115.879,87.366,101.907,92.435,94.832,103.888,113.662],"fsync_ms":[43.746,46.6,26.699,38.897,40.915,28.589,23.713,28.066,25.316,28.592,24.632,28.9]}
{"run":"new","operation":"remove_500","count":10000,"ms":[190.962,216.515,160.094,231.564,234.761,201.591,156.835,220.879,146.335,178.796,157.623,180.763],"cpu_ms":[65.659,46.295,44.285,63.723,45.567,47.325,43.723,43.367,46.182,45.494,42.993,60.585],"commit_ms":[81.725,93.56,77.195,101.257,110.424,90.349,72.251,103.352,63.42,76.247,70.437,79.89],"fsync_ms":[23.07,33.885,22.597,33.171,38.959,37.088,21.341,37.554,19.672,24.295,20.939,23.617]}
{"run":"new","operation":"collect","count":100000,"ms":[37.023,36.497,36.749,37.111,37.396,37.605,37.11,36.694,36.67,37.824,37.713,37.67],"selects":2,"connections":2,"vm_k":600}
{"run":"new","operation":"put","count":100000,"ms":[123.445,142.088,127.069,117.764,108.017,101.137,62.987,69.874,57.006,79.045,79.868,102.207],"selects":1,"connections":3,"vm_k":0}
{"run":"new","operation":"put_breakdown","count":100000,"ms":[112.425,139.156,134.408,107.551,121.848,116.608,66.835,99.869,135.978,78.421,88.879,74.949],"cpu_ms":[5.899,5.851,6.173,6.904,5.957,5.519,4.112,4.3,4.904,6.835,7.374,6.517],"commit_ms":[85.357,108.681,101.903,82.745,94.581,86.231,53.876,76.793,108.952,58.396,67.357,60.755],"fsync_ms":[23.713,27.187,28.75,20.425,23.68,26.989,10.394,20.429,23.914,15.61,16.832,10.059]}
{"run":"new","operation":"publish","count":100000,"ms":[26.786,22.713,22.84,28.928,34.307,27.48,36.676,30.944,44.111,23.058,19.781,34.496],"units":1,"selects":4,"connections":3}
{"run":"new","operation":"commit","count":100000,"ms":[47.178,60.936,62.349,60.764,54.621,62.448,60.687,69.056,70.539,36.092,38.144,75.137],"units":1,"selects":8,"connections":3}
{"run":"new","operation":"commit_sweep","count":100000,"ms":[26.818,29.941,34.152,28.205,27.785,30.04,28.529,29.913,35.308,16.971,20.906,35.56],"units":1}
```

## 限制记录

dedup 取消一次多余回查，new 同时逐件验证。checks 为独立核验次数，history_ms 为各次调用中历史核验总耗时的平均值，per_check_ms 按核验顺序分别取中位数。

```jsonl
{"run":"base","operation":"metadata","count":0,"ms":[0.801,0.935,0.785],"selects":2,"connections":1,"vm_k":0}
{"run":"base","operation":"delete_small","count":0,"ms":[253.709,256.882,228.083],"checks":6,"history_ms":3.093,"per_check_ms":[0.461,0.381,0.582,0.49,0.503,0.631]}
{"run":"base","operation":"metadata","count":1000,"ms":[82.425,81.928,81.593],"selects":2,"connections":1,"vm_k":0}
{"run":"base","operation":"delete_small","count":1000,"ms":[718.685,757.823,751.864],"checks":6,"history_ms":490.371,"per_check_ms":[81.66,82.147,81.809,81.606,82.012,81.277]}
{"run":"base","operation":"metadata","count":2000,"ms":[162.557,264.981,162.938],"selects":2,"connections":1,"vm_k":0}
{"run":"base","operation":"delete_small","count":2000,"ms":[1443.939,1305.471,1224.437],"checks":6,"history_ms":1103.137,"per_check_ms":[162.631,162.36,229.285,162.379,161.55,162.36]}
{"run":"base","operation":"metadata","count":5000,"ms":[410.855,514.868,420.357],"selects":2,"connections":1,"vm_k":0}
{"run":"base","operation":"delete_small","count":5000,"ms":[2964.466,2923.717,2882.423],"checks":6,"history_ms":2664.559,"per_check_ms":[406.586,514.06,405.916,409.753,514.96,412.095]}
{"run":"dedup","operation":"metadata","count":0,"ms":[0.831,0.836,0.814],"selects":2,"connections":1,"vm_k":0}
{"run":"dedup","operation":"delete_small","count":0,"ms":[232.642,231.997,336.494],"checks":5,"history_ms":2.596,"per_check_ms":[0.394,0.381,0.444,0.415,0.738]}
{"run":"dedup","operation":"metadata","count":1000,"ms":[80.525,80.638,80.198],"selects":2,"connections":1,"vm_k":0}
{"run":"dedup","operation":"delete_small","count":1000,"ms":[655.53,623.346,608.887],"checks":5,"history_ms":407.599,"per_check_ms":[79.892,79.392,89.259,79.406,80.173]}
{"run":"dedup","operation":"metadata","count":2000,"ms":[159.696,159.418,159.343],"selects":2,"connections":1,"vm_k":0}
{"run":"dedup","operation":"delete_small","count":2000,"ms":[1002.859,1026.756,936.82],"checks":5,"history_ms":808.463,"per_check_ms":[158.718,160.35,160.907,159.048,159.027]}
{"run":"dedup","operation":"metadata","count":5000,"ms":[413.459,440.629,411.549],"selects":2,"connections":1,"vm_k":0}
{"run":"dedup","operation":"delete_small","count":5000,"ms":[2269.263,2276.553,2338.991],"checks":5,"history_ms":2052.826,"per_check_ms":[407.205,407.532,406.576,405.706,409.083]}
{"run":"new","operation":"metadata","count":0,"ms":[0.81,0.785,0.726],"selects":2,"connections":1,"vm_k":0}
{"run":"new","operation":"delete_small","count":0,"ms":[278.032,233.402,207.778],"checks":5,"history_ms":2.889,"per_check_ms":[0.59,0.49,0.695,0.54,0.7]}
{"run":"new","operation":"metadata","count":1000,"ms":[60.635,60.34,60.688],"selects":2,"connections":1,"vm_k":0}
{"run":"new","operation":"delete_small","count":1000,"ms":[617.022,570.704,604.678],"checks":5,"history_ms":323.688,"per_check_ms":[61.324,61.241,61.799,60.987,61.565]}
{"run":"new","operation":"metadata","count":2000,"ms":[126.059,125.269,128.284],"selects":2,"connections":1,"vm_k":0}
{"run":"new","operation":"delete_small","count":2000,"ms":[900.122,917.77,890.797],"checks":5,"history_ms":614.177,"per_check_ms":[121.984,122.096,125.837,122.127,121.395]}
{"run":"new","operation":"metadata","count":5000,"ms":[303.718,304.311,303.806],"selects":2,"connections":1,"vm_k":0}
{"run":"new","operation":"delete_small","count":5000,"ms":[1731.641,1743.867,1834.208],"checks":5,"history_ms":1537.217,"per_check_ms":[301.997,300.679,305.882,303.038,306.161]}
```

## 租约与物理回收

leases 在同一合成库比对有无部分索引。indexed 仍逐个提交，new 每批最多 128 项。reader_wait 从回收者开始处理第一件实物时测量另一个读者获取实例锁的等待。

```jsonl
{"run":"leases","operation":"claim_unindexed","count":500,"ms":[19.276,19.447,19.343],"selects":1,"connections":1,"vm_k":1269}
{"run":"leases","operation":"claim_indexed","count":500,"ms":[1.773,1.946,1.99],"selects":1,"connections":1,"vm_k":19}
{"run":"leases","operation":"claim_unindexed","count":1000,"ms":[72.856,73.061,72.431],"selects":1,"connections":1,"vm_k":5039}
{"run":"leases","operation":"claim_indexed","count":1000,"ms":[2.74,2.789,2.988],"selects":1,"connections":1,"vm_k":40}
{"run":"leases","operation":"claim_unindexed","count":2000,"ms":[287.726,284.221,287.628],"selects":1,"connections":1,"vm_k":20078}
{"run":"leases","operation":"claim_indexed","count":2000,"ms":[5.201,19.232,5.094],"selects":1,"connections":1,"vm_k":82}
{"run":"base","operation":"reclaim","count":16,"ms":[660.912,720.043,666.255],"cpu_ms":[28.556,38.532,40.259],"commit_ms":[481.52,542.521,488.532],"fsync_ms":[160.36,152.946,152.21]}
{"run":"base","operation":"reader_wait","count":16,"ms":[633.777,688.247,635.965],"connections":18,"selects":2}
{"run":"base","operation":"reclaim","count":32,"ms":[1447.138,2180.707,1641.032],"cpu_ms":[62.258,61.351,70.067],"commit_ms":[1122.734,1798.349,1248.442],"fsync_ms":[285.543,345.747,351.527]}
{"run":"base","operation":"reader_wait","count":32,"ms":[1416.786,2139.566,1602.253],"connections":34,"selects":2}
{"run":"base","operation":"reclaim","count":64,"ms":[3224.913,3120.71,3136.802],"cpu_ms":[120.874,143.113,133.992],"commit_ms":[2320.379,2375.282,2407.403],"fsync_ms":[830.432,650.933,641.691]}
{"run":"base","operation":"reader_wait","count":64,"ms":[3182.869,3090.939,3100.782],"connections":66,"selects":2}
{"run":"base","operation":"reclaim","count":129,"ms":[5889.581,6099.984,6887.458],"cpu_ms":[271.046,244.858,256.554],"commit_ms":[4427.218,4643.777,5270.172],"fsync_ms":[1289.379,1300.571,1450.773]}
{"run":"base","operation":"reader_wait","count":129,"ms":[5857.549,6062.222,6842.073],"connections":131,"selects":2}
{"run":"indexed","operation":"reclaim","count":16,"ms":[756.919,752.989,687.199],"cpu_ms":[32.376,38.695,45.358],"commit_ms":[555.576,549.735,500.445],"fsync_ms":[179.23,178.063,158.449]}
{"run":"indexed","operation":"reader_wait","count":16,"ms":[722.005,722.883,661.1],"connections":18,"selects":2}
{"run":"indexed","operation":"reclaim","count":32,"ms":[1400.919,1484.041,1592.886],"cpu_ms":[71.956,75.271,53.567],"commit_ms":[1050.217,1104.958,1207.12],"fsync_ms":[307.549,333.087,352.64]}
{"run":"indexed","operation":"reader_wait","count":32,"ms":[1365.023,1453.998,1564.098],"connections":34,"selects":2}
{"run":"indexed","operation":"reclaim","count":64,"ms":[2694.163,2935.209,2769.009],"cpu_ms":[131.502,125.659,145.555],"commit_ms":[1990.902,2228.96,2040.016],"fsync_ms":[619.489,628.859,635.484]}
{"run":"indexed","operation":"reader_wait","count":64,"ms":[2664.997,2905.936,2717.712],"connections":66,"selects":2}
{"run":"indexed","operation":"reclaim","count":129,"ms":[6635.424,6167.121,6556.515],"cpu_ms":[290.307,312.81,308.071],"commit_ms":[5026.125,4679.404,5004.566],"fsync_ms":[1426.754,1285.551,1357.736]}
{"run":"indexed","operation":"reader_wait","count":129,"ms":[6599.091,6117.634,6517.4],"connections":131,"selects":2}
{"run":"new","operation":"reclaim","count":16,"ms":[111.296,85.567,75.035,84.852,84.958],"cpu_ms":[8.599,9.591,8.473,8.367,8.182],"commit_ms":[86.893,73.041,62.45,71.13,69.147],"fsync_ms":[17.882,4.927,5.751,7.286,9.262]}
{"run":"new","operation":"reader_wait","count":16,"ms":[57.7,39.363,40.983,46.024,53.85],"connections":3,"selects":2}
{"run":"new","operation":"reclaim","count":32,"ms":[81.885,81.958,77.176,64.324,52.383],"cpu_ms":[9.382,8.629,11.536,11.78,10.508],"commit_ms":[67.344,67.704,63.008,47.81,39.036],"fsync_ms":[6.648,6.731,4.408,6.345,4.472]}
{"run":"new","operation":"reader_wait","count":32,"ms":[50.634,42.028,46.123,45.238,27.057],"connections":3,"selects":2}
{"run":"new","operation":"reclaim","count":64,"ms":[82.763,81.27,62.058,77.272,88.887],"cpu_ms":[13.024,12.563,12.806,12.223,12.051],"commit_ms":[66.422,58.342,45.013,55.763,71.119],"fsync_ms":[4.65,11.452,5.531,10.166,6.565]}
{"run":"new","operation":"reader_wait","count":64,"ms":[42.917,54.322,31.718,54.198,54.087],"connections":3,"selects":2}
{"run":"new","operation":"reclaim","count":129,"ms":[101.764,114.161,146.901,128.984,121.199],"cpu_ms":[22.533,22.317,22.416,22.626,22.455],"commit_ms":[71.527,84.41,109.946,91.956,82.515],"fsync_ms":[9.17,8.913,15.802,15.671,17.323]}
{"run":"new","operation":"reader_wait","count":129,"ms":[83.909,86.088,92.678,95.884,89.801],"connections":4,"selects":2}
```

## 成稿交付

batched 只合并事务。new 还并行写独立临时文件，fsync_ms 计时间区间并集。attachments 每次含两件各 count MiB 的不同字节，peak 字段为 Python 分配峰值字节。initial 与 pair 分别为批量初版及只修复交付和暂存的版本。

```jsonl
{"run":"base","operation":"delivered","count":1,"ms":[87.505,146.473,120.012],"cpu_ms":[6.319,7.645,7.372],"commit_ms":[67.987,120.582,91.821],"fsync_ms":[15.253,20.525,21.485],"selects":2,"connections":3}
{"run":"base","operation":"delivered","count":16,"ms":[1946.309,1964.383,2089.595],"cpu_ms":[110.037,100.824,114.253],"commit_ms":[1524.744,1502.206,1614.665],"fsync_ms":[349.368,397.194,400.76],"selects":32,"connections":48}
{"run":"base","operation":"delivered","count":32,"ms":[3752.361,4617.612,4574.625],"cpu_ms":[202.661,230.711,311.014],"commit_ms":[2882.634,3634.437,3485.796],"fsync_ms":[739.44,839.326,854.714],"selects":64,"connections":96}
{"run":"base","operation":"delivered","count":65,"ms":[9110.666,10248.713,11395.668],"cpu_ms":[436.222,447.157,426.398],"commit_ms":[7110.328,8032.97,9073.944],"fsync_ms":[1720.969,1929.418,2061.028],"selects":130,"connections":195}
{"run":"batched","operation":"delivered","count":1,"ms":[152.669,132.93,135.456],"cpu_ms":[6.624,6.189,4.687],"commit_ms":[118.891,104.429,104.681],"fsync_ms":[29.777,24.767,27.896],"selects":1,"connections":3}
{"run":"batched","operation":"delivered","count":16,"ms":[317.255,315.037,264.829],"cpu_ms":[11.982,16.946,16.231],"commit_ms":[114.988,112.999,99.39],"fsync_ms":[194.442,190.44,154.442],"selects":1,"connections":3}
{"run":"batched","operation":"delivered","count":32,"ms":[627.167,740.888,616.654],"cpu_ms":[30.756,35.025,31.771],"commit_ms":[230.589,246.167,225.526],"fsync_ms":[375.556,470.488,368.965],"selects":2,"connections":6}
{"run":"batched","operation":"delivered","count":65,"ms":[1399.42,1410.146,1436.156],"cpu_ms":[74.549,75.042,58.157],"commit_ms":[575.077,534.95,586.86],"fsync_ms":[773.154,821.593,810.503],"selects":5,"connections":15}
{"run":"new","operation":"delivered","count":1,"ms":[123.892,113.995,112.786],"cpu_ms":[7.039,7.941,7.563],"commit_ms":[89.222,87.069,83.069],"fsync_ms":[29.972,21.63,24.366],"fsync_count":[3,3,3],"selects":1,"connections":3}
{"run":"new","operation":"delivered","count":16,"ms":[167.127,131.02,147.416],"cpu_ms":[21.609,22.274,25.273],"commit_ms":[100.913,74.569,84.938],"fsync_ms":[58.935,48.817,52.912],"fsync_count":[18,18,18],"selects":1,"connections":3}
{"run":"new","operation":"delivered","count":32,"ms":[297.089,292.977,315.609],"cpu_ms":[41.609,52.474,47.483],"commit_ms":[168.153,175.298,183.628],"fsync_ms":[112.559,99.53,116.307],"fsync_count":[36,36,36],"selects":2,"connections":6}
{"run":"new","operation":"delivered","count":65,"ms":[784.598,940.754,740.118],"cpu_ms":[107.256,107.954,99.776],"commit_ms":[513.536,611.536,454.741],"fsync_ms":[233.289,288.423,250.803],"fsync_count":[75,75,75],"selects":5,"connections":15}
{"run":"base","operation":"attachments","count":8,"sample":0,"save_peak":10503173,"publish_peak":8429884,"export_peak":8745908}
{"run":"base","operation":"attachments","count":8,"sample":1,"save_peak":10501885,"publish_peak":8423851,"export_peak":8738033}
{"run":"base","operation":"attachments","count":32,"sample":0,"save_peak":35666861,"publish_peak":33588501,"export_peak":33954302}
{"run":"base","operation":"attachments","count":32,"sample":1,"save_peak":35666701,"publish_peak":33588317,"export_peak":33954006}
{"run":"initial","operation":"attachments","count":8,"sample":0,"save_peak":16796008,"publish_peak":16820652}
{"run":"initial","operation":"attachments","count":8,"sample":1,"save_peak":16794624,"publish_peak":16813891}
{"run":"initial","operation":"attachments","count":32,"sample":0,"save_peak":67126088,"publish_peak":67145541}
{"run":"initial","operation":"attachments","count":32,"sample":1,"save_peak":67126088,"publish_peak":67145581}
{"run":"pair","operation":"attachments","count":8,"sample":0,"save_peak":10503573,"publish_peak":8432059,"export_peak":16839512}
{"run":"pair","operation":"attachments","count":8,"sample":1,"save_peak":10502101,"publish_peak":8425242,"export_peak":16830327}
{"run":"pair","operation":"attachments","count":32,"sample":0,"save_peak":35667709,"publish_peak":33591085,"export_peak":67186312}
{"run":"pair","operation":"attachments","count":32,"sample":1,"save_peak":35667293,"publish_peak":33590580,"export_peak":67185839}
{"run":"new","operation":"attachments","count":8,"sample":0,"save_peak":10503493,"publish_peak":8431786,"export_peak":8747779}
{"run":"new","operation":"attachments","count":8,"sample":1,"save_peak":10502261,"publish_peak":8425738,"export_peak":8739939}
{"run":"new","operation":"attachments","count":8,"sample":2,"save_peak":10501885,"publish_peak":8424986,"export_peak":8738595}
{"run":"new","operation":"attachments","count":32,"sample":0,"save_peak":35667037,"publish_peak":33589956,"export_peak":33955710}
{"run":"new","operation":"attachments","count":32,"sample":1,"save_peak":35667013,"publish_peak":33590348,"export_peak":33956022}
{"run":"new","operation":"attachments","count":32,"sample":2,"save_peak":35666933,"publish_peak":33589852,"export_peak":33955158}
```

## 组合复核 · 版本链与历史作业

每个版本两项作业。除最新版外均已被替代。full 为第一轮完整来源索引，partial 只索引需处理的作业。
py311 使用相同修改，Python 3.11.18、SQLite 3.55.0。chain_jobs 在保存点内删除后回滚。

```jsonl
{"run":"base","operation":"chain_jobs","count":500,"ms":[23.07,23.01,23.182],"selects":2,"connections":1,"vm_k":962}
{"run":"base","operation":"reschedule_latest","count":500,"ms":[1.297,1.317,1.307],"selects":0,"connections":1,"vm_k":12}
{"run":"base","operation":"chain_jobs","count":1000,"ms":[76.974,76.359,75.987],"selects":2,"connections":1,"vm_k":3675}
{"run":"base","operation":"reschedule_latest","count":1000,"ms":[1.582,1.609,1.554],"selects":0,"connections":1,"vm_k":24}
{"run":"base","operation":"chain_jobs","count":2000,"ms":[320.925,317.26,317.682],"selects":2,"connections":1,"vm_k":14351}
{"run":"base","operation":"reschedule_latest","count":2000,"ms":[2.249,2.003,2.004],"selects":0,"connections":1,"vm_k":48}
{"run":"full","operation":"chain_jobs","count":500,"ms":[123.99,123.617,126.145],"selects":2,"connections":1,"vm_k":2849}
{"run":"full","operation":"reschedule_latest","count":500,"ms":[1.404,1.347,1.405],"selects":0,"connections":1,"vm_k":5}
{"run":"full","operation":"chain_jobs","count":1000,"ms":[516.387,481.992,486.959],"selects":2,"connections":1,"vm_k":11199}
{"run":"full","operation":"reschedule_latest","count":1000,"ms":[1.869,1.829,1.804],"selects":0,"connections":1,"vm_k":10}
{"run":"full","operation":"chain_jobs","count":2000,"ms":[2070.369,2063.253,2067.584],"selects":2,"connections":1,"vm_k":44398}
{"run":"full","operation":"reschedule_latest","count":2000,"ms":[2.455,2.502,2.432],"selects":0,"connections":1,"vm_k":20}
{"run":"partial","operation":"chain_jobs","count":500,"ms":[10.823,12.888,13.194],"selects":2,"connections":1,"vm_k":110}
{"run":"partial","operation":"reschedule_latest","count":500,"ms":[1.392,1.508,1.46],"selects":0,"connections":1,"vm_k":0}
{"run":"partial","operation":"chain_jobs","count":1000,"ms":[17.773,17.716,17.672],"selects":2,"connections":1,"vm_k":220}
{"run":"partial","operation":"reschedule_latest","count":1000,"ms":[1.193,1.14,1.151],"selects":0,"connections":1,"vm_k":0}
{"run":"partial","operation":"chain_jobs","count":2000,"ms":[66.33,67.942,65.55],"selects":2,"connections":1,"vm_k":440}
{"run":"partial","operation":"reschedule_latest","count":2000,"ms":[1.112,1.033,1.037],"selects":0,"connections":1,"vm_k":0}
{"run":"py311","operation":"chain_jobs","count":500,"ms":[9.407,9.407,9.47],"selects":2,"connections":1,"vm_k":110}
{"run":"py311","operation":"reschedule_latest","count":500,"ms":[1.026,1.124,1.022],"selects":0,"connections":1,"vm_k":0}
{"run":"py311","operation":"chain_jobs","count":1000,"ms":[18.292,18.632,19.107],"selects":2,"connections":1,"vm_k":221}
{"run":"py311","operation":"reschedule_latest","count":1000,"ms":[1.303,1.071,1.437],"selects":0,"connections":1,"vm_k":0}
{"run":"py311","operation":"chain_jobs","count":2000,"ms":[90.619,92.955,74.151],"selects":2,"connections":1,"vm_k":442}
{"run":"py311","operation":"reschedule_latest","count":2000,"ms":[1.135,1.113,1.402],"selects":0,"connections":1,"vm_k":0}
```

## 组合复核 · 来源分页、作业与备份

切换作业部分索引后复测。来源分页与作业按 partial、base、base、partial 顺序每组 5 次。
其余复测为删除空作业版本链、复制备份、验证、恢复预检和阅读。

```jsonl
{"run":"base","operation":"entries_2_pages","count":20000,"ms":[102.37,120.981,113.789,147.222,112.312,96.874,90.654,103.083,95.884,88.13],"selects":107,"connections":2,"vm_k":1102}
{"run":"base","operation":"entries_read_only","count":20000,"ms":[6.773,7.148,6.607,6.421,6.419,4.334,4.303,4.285,4.317,4.298],"selects":7,"connections":1,"vm_k":160}
{"run":"base","operation":"reschedule_100","count":40000,"ms":[852.013,858.003,836.797,837.065,845.166,840.677,841.34,862.918,842.758,853.093],"selects":0,"connections":1,"vm_k":24092}
{"run":"base","operation":"claim","count":40000,"ms":[125.929,134.279,135.411,177.69,155.903,130.826,133.874,130.059,130.872,122.954],"selects":2,"connections":1,"vm_k":800}
{"run":"partial","operation":"entries_2_pages","count":20000,"ms":[76.671,79.77,121.838,84.686,99.889,77.873,62.121,82.167,93.063,86.828],"selects":11,"connections":2,"vm_k":2}
{"run":"partial","operation":"entries_read_only","count":20000,"ms":[1.344,1.17,1.29,1.287,1.012,1.314,1.17,1.368,1.301,1.432],"selects":4,"connections":1,"vm_k":0}
{"run":"partial","operation":"reschedule_100","count":40000,"ms":[72.881,63.829,63.68,59.477,61.754,71.936,69.866,622.327,80.663,62.777],"selects":0,"connections":1,"vm_k":45}
{"run":"partial","operation":"claim","count":40000,"ms":[36.309,39.039,28.803,29.807,28.259,39.8,36.881,34.966,34.048,53.252],"selects":2,"connections":1,"vm_k":0}
{"run":"partial","operation":"chain","count":500,"ms":[4.607,4.303,4.712],"selects":1,"connections":1,"vm_k":52}
{"run":"partial","operation":"chain","count":1000,"ms":[8.16,8.162,7.872],"selects":1,"connections":1,"vm_k":104}
{"run":"partial","operation":"chain","count":2000,"ms":[15.676,15.592,15.877],"selects":1,"connections":1,"vm_k":208}
{"run":"partial","operation":"backup","count":250,"ms":[499.562],"database_bytes":2461696}
{"run":"partial","operation":"verify","count":250,"ms":[123.367,125.725,126.605],"selects":38,"connections":1,"vm_k":286,"peak_bytes":71550}
{"run":"partial","operation":"restore_check","count":250,"ms":[449.29]}
{"run":"partial","operation":"backup","count":500,"ms":[664.558],"database_bytes":4612096}
{"run":"partial","operation":"verify","count":500,"ms":[286.139,296.479,341.68],"selects":38,"connections":1,"vm_k":573,"peak_bytes":72476}
{"run":"partial","operation":"restore_check","count":500,"ms":[706.21]}
{"run":"partial","operation":"backup","count":1000,"ms":[1096.712],"database_bytes":8806400}
{"run":"partial","operation":"verify","count":1000,"ms":[487.271,555.584,484.155],"selects":38,"connections":1,"vm_k":1150,"peak_bytes":72311}
{"run":"partial","operation":"restore_check","count":1000,"ms":[1235.428]}
{"run":"partial","operation":"block_first","count":40000,"ms":[1.261,1.235,1.203],"selects":6,"connections":1,"vm_k":0}
{"run":"partial","operation":"block_last","count":40000,"ms":[1.208,1.203,1.203],"selects":6,"connections":1,"vm_k":0}
{"run":"partial","operation":"block_missing","count":40000,"ms":[0.848,0.897,0.901],"selects":4,"connections":1,"vm_k":0}
{"run":"partial","operation":"block_page","count":40000,"ms":[23.909,21.006,24.055],"selects":6,"connections":1,"vm_k":0}
```

## 组合复核 · 版本详情与暂存密度

每个修订各含 8 KiB 合成质量字段。另两类输入分别为全部待录入和全部已关闭。
first 为首次按未结束记录查找，final 为按状态和期限筛选、按需尝试有限范围的有序查找。
pending_2_pages 连读两页，各 25 项，含取游标和持久化游标。

```jsonl
{"run":"base","operation":"source_versions","count":250,"ms":[4.059,3.882,3.813,3.999,3.879],"selects":5,"connections":1,"vm_k":4,"peak_bytes":4370289}
{"run":"base","operation":"source_versions","count":500,"ms":[7.456,7.156,7.972,106.818,7.629],"selects":5,"connections":1,"vm_k":9,"peak_bytes":8730539}
{"run":"base","operation":"source_versions","count":1000,"ms":[27.124,21.751,26.713,28.224,29.805],"selects":5,"connections":1,"vm_k":19,"peak_bytes":17445569}
{"run":"base","operation":"source_versions","count":2000,"ms":[40.27,43.167,42.324,38.838,39.689],"selects":5,"connections":1,"vm_k":38,"peak_bytes":34866913}
{"run":"first","operation":"source_versions","count":250,"ms":[8.455,8.245,7.816,6.881,6.736],"selects":5,"connections":1,"vm_k":4,"peak_bytes":4372317}
{"run":"first","operation":"source_versions","count":500,"ms":[11.642,11.752,11.472,11.647,11.981],"selects":5,"connections":1,"vm_k":9,"peak_bytes":8731591}
{"run":"first","operation":"source_versions","count":1000,"ms":[23.634,23.488,23.115,22.777,22.323],"selects":5,"connections":1,"vm_k":18,"peak_bytes":17448697}
{"run":"first","operation":"source_versions","count":2000,"ms":[45.712,45.083,45.774,44.797,45.886],"selects":5,"connections":1,"vm_k":36,"peak_bytes":34867175}
{"run":"final","operation":"source_versions","count":250,"ms":[2.069,2.248,2.012,1.993,2.002],"selects":5,"connections":1,"vm_k":5,"peak_bytes":153605}
{"run":"final","operation":"source_versions","count":500,"ms":[3.059,3.037,3.034,3.088,3.035],"selects":5,"connections":1,"vm_k":10,"peak_bytes":280255}
{"run":"final","operation":"source_versions","count":1000,"ms":[5.211,5.052,5.034,5.15,4.977],"selects":5,"connections":1,"vm_k":20,"peak_bytes":527535}
{"run":"final","operation":"source_versions","count":2000,"ms":[8.951,8.949,8.848,8.893,8.981],"selects":5,"connections":1,"vm_k":40,"peak_bytes":1008113}
{"run":"base","operation":"open_4_empty_groups","count":2500,"ms":[14.212,14.096,14.302],"selects":8,"connections":4,"vm_k":280}
{"run":"base","operation":"pending_2_pages","count":2500,"ms":[75.018,77.948,79.157],"selects":5,"connections":2,"vm_k":2}
{"run":"base","operation":"open_4_empty_groups","count":5000,"ms":[25.193,25.278,25.357],"selects":8,"connections":4,"vm_k":560}
{"run":"base","operation":"pending_2_pages","count":5000,"ms":[79.943,78.991,77.09],"selects":5,"connections":2,"vm_k":2}
{"run":"base","operation":"open_4_empty_groups","count":10000,"ms":[49.614,49.352,49.253],"selects":8,"connections":4,"vm_k":1120}
{"run":"base","operation":"pending_2_pages","count":10000,"ms":[82.005,74.841,66.985],"selects":5,"connections":2,"vm_k":2}
{"run":"base","operation":"open_4_empty_groups","count":20000,"ms":[103.586,101.416,101.132],"selects":8,"connections":4,"vm_k":2240}
{"run":"base","operation":"pending_2_pages","count":20000,"ms":[85.137,98.098,88.89],"selects":5,"connections":2,"vm_k":2}
{"run":"first","operation":"open_4_empty_groups","count":2500,"ms":[12.431,12.039,12.02],"selects":8,"connections":4,"vm_k":156}
{"run":"first","operation":"pending_2_pages","count":2500,"ms":[81.283,83.977,94.844],"selects":5,"connections":2,"vm_k":173}
{"run":"first","operation":"open_4_empty_groups","count":5000,"ms":[25.121,24.799,24.686],"selects":8,"connections":4,"vm_k":315}
{"run":"first","operation":"pending_2_pages","count":5000,"ms":[74.069,96.958,90.996],"selects":5,"connections":2,"vm_k":340}
{"run":"first","operation":"open_4_empty_groups","count":10000,"ms":[55.024,51.598,51.118],"selects":8,"connections":4,"vm_k":630}
{"run":"first","operation":"pending_2_pages","count":10000,"ms":[112.189,118.954,122.826],"selects":5,"connections":2,"vm_k":671}
{"run":"first","operation":"open_4_empty_groups","count":20000,"ms":[174.103,173.849,174.796],"selects":8,"connections":4,"vm_k":1260}
{"run":"first","operation":"pending_2_pages","count":20000,"ms":[205.498,205.892,194.823],"selects":5,"connections":2,"vm_k":1332}
{"run":"final","operation":"open_4_empty_groups","count":2500,"ms":[3.604,3.611,3.551],"selects":8,"connections":4,"vm_k":0}
{"run":"final","operation":"pending_2_pages","count":2500,"ms":[39.223,49.844,54.014],"selects":7,"connections":2,"vm_k":2}
{"run":"final","operation":"open_4_empty_groups","count":5000,"ms":[3.564,3.491,3.525],"selects":8,"connections":4,"vm_k":0}
{"run":"final","operation":"pending_2_pages","count":5000,"ms":[57.97,58.944,43.009],"selects":7,"connections":2,"vm_k":2}
{"run":"final","operation":"open_4_empty_groups","count":10000,"ms":[3.552,3.586,3.501],"selects":8,"connections":4,"vm_k":0}
{"run":"final","operation":"pending_2_pages","count":10000,"ms":[62.079,47.962,47.117],"selects":7,"connections":2,"vm_k":2}
{"run":"final","operation":"open_4_empty_groups","count":20000,"ms":[3.63,3.512,3.579],"selects":8,"connections":4,"vm_k":0}
{"run":"final","operation":"pending_2_pages","count":20000,"ms":[38.839,46.081,47.925],"selects":7,"connections":2,"vm_k":2}
{"run":"final","operation":"stages_5_groups","count":20000,"ms":[4.613,4.42,4.456],"selects":10,"connections":5,"vm_k":0}
{"run":"final","operation":"preparing_restart","count":20000,"ms":[0.544,0.477,0.489],"selects":1,"connections":1,"vm_k":0}
{"run":"final","operation":"closed_sweep","count":20000,"ms":[2.136,2.175,2.116],"selects":5,"connections":4,"vm_k":0}
{"run":"final","operation":"stages_5_groups","count":40000,"ms":[4.433,4.356,4.404],"selects":10,"connections":5,"vm_k":0}
{"run":"final","operation":"preparing_restart","count":40000,"ms":[0.541,0.477,0.551],"selects":1,"connections":1,"vm_k":0}
{"run":"final","operation":"closed_sweep","count":40000,"ms":[2.122,2.1,2.09],"selects":5,"connections":4,"vm_k":0}
```

## 组合复核 · 历史存储类型与单份成稿读取

typed 为核对所有列类型后载入历史的结果。delivery 固定两份成稿与其余失败任务，
cold 从数据库回查，loaded 已载入全部任务。old 和 new 分别读取最早和最新任务。
resolutions 是另行统计的规范路径解析次数。filter 在判断新旧后跳过无关工作根，
snapshot 进一步在生成内存快照时就筛选。ab-new 和 ab-base 为独立的交替回放，
依次运行候选、基线、基线、候选，每组 5 次。

```jsonl
{"run":"typed","operation":"history_0","tasks":1000,"ms":[46.493,35.796,32.591,32.37,33.393],"selects":15,"vm_k":140}
{"run":"typed","operation":"history_0","tasks":2000,"ms":[73.402,75.668,77.282,102.353,76.673],"selects":30,"vm_k":282}
{"run":"typed","operation":"history_0","tasks":4000,"ms":[139.444,143.026,114.418,123.841,145.503],"selects":60,"vm_k":566}
{"run":"typed","operation":"history_2","tasks":100,"ms":[383.225,372.971,420.422,356.899,324.791],"selects":3,"vm_k":21}
{"run":"base","operation":"delivery_cold_old","tasks":500,"ms":[111.502,109.318,105.352,107.223,101.146],"selects":5,"vm_k":4,"resolutions":503}
{"run":"base","operation":"delivery_cold_new","tasks":500,"ms":[4.398,4.854,4.517,4.954,5.33],"selects":5,"vm_k":4,"resolutions":4}
{"run":"base","operation":"delivery_loaded_old","tasks":500,"ms":[104.123,102.518,101.356,101.46,104.969],"selects":1,"vm_k":4,"resolutions":502}
{"run":"base","operation":"delivery_loaded_new","tasks":500,"ms":[5.45,4.985,5.069,4.685,4.75],"selects":1,"vm_k":4,"resolutions":3}
{"run":"base","operation":"delivery_cold_old","tasks":1000,"ms":[157.95,157.431,157.637,158.011,165.752],"selects":5,"vm_k":8,"resolutions":1003}
{"run":"base","operation":"delivery_cold_new","tasks":1000,"ms":[11.202,11.307,10.523,17.839,11.139],"selects":5,"vm_k":8,"resolutions":4}
{"run":"base","operation":"delivery_loaded_old","tasks":1000,"ms":[155.463,163.856,154.642,155.734,151.351],"selects":1,"vm_k":8,"resolutions":1002}
{"run":"base","operation":"delivery_loaded_new","tasks":1000,"ms":[5.17,5.076,5.086,6.681,8.427],"selects":1,"vm_k":8,"resolutions":3}
{"run":"base","operation":"delivery_cold_old","tasks":2000,"ms":[430.789,445.206,437.034,440.629,391.924],"selects":5,"vm_k":16,"resolutions":2003}
{"run":"base","operation":"delivery_cold_new","tasks":2000,"ms":[13.304,15.059,21.356,26.915,19.182],"selects":5,"vm_k":16,"resolutions":4}
{"run":"base","operation":"delivery_loaded_old","tasks":2000,"ms":[393.72,401.987,388.257,402.014,410.184],"selects":1,"vm_k":16,"resolutions":2002}
{"run":"base","operation":"delivery_loaded_new","tasks":2000,"ms":[13.781,13.805,15.952,16.737,16.181],"selects":1,"vm_k":16,"resolutions":3}
{"run":"base","operation":"delivery_cold_old","tasks":4000,"ms":[866.75,684.23,610.418,623.751,621.056],"selects":5,"vm_k":32,"resolutions":4003}
{"run":"base","operation":"delivery_cold_new","tasks":4000,"ms":[16.304,15.664,15.818,16.079,16.06],"selects":5,"vm_k":32,"resolutions":4}
{"run":"base","operation":"delivery_loaded_old","tasks":4000,"ms":[618.174,615.896,625.265,611.328,613.69],"selects":1,"vm_k":32,"resolutions":4002}
{"run":"base","operation":"delivery_loaded_new","tasks":4000,"ms":[30.746,34.603,28.318,33.068,27.5],"selects":1,"vm_k":32,"resolutions":3}
{"run":"filter","operation":"delivery_cold_old","tasks":500,"ms":[5.264,5.077,5.145,4.833,8.978],"selects":5,"vm_k":7,"resolutions":4}
{"run":"filter","operation":"delivery_cold_new","tasks":500,"ms":[4.642,4.676,4.786,4.585,4.549],"selects":5,"vm_k":7,"resolutions":4}
{"run":"filter","operation":"delivery_loaded_old","tasks":500,"ms":[3.941,3.869,3.856,3.828,6.879],"selects":1,"vm_k":7,"resolutions":3}
{"run":"filter","operation":"delivery_loaded_new","tasks":500,"ms":[3.502,3.406,3.478,3.391,3.457],"selects":1,"vm_k":7,"resolutions":3}
{"run":"filter","operation":"delivery_cold_old","tasks":1000,"ms":[7.869,7.877,7.906,8.114,8.199],"selects":5,"vm_k":14,"resolutions":4}
{"run":"filter","operation":"delivery_cold_new","tasks":1000,"ms":[19.761,9.609,7.489,8.792,6.999],"selects":5,"vm_k":14,"resolutions":4}
{"run":"filter","operation":"delivery_loaded_old","tasks":1000,"ms":[10.256,11.193,10.476,10.467,8.802],"selects":1,"vm_k":14,"resolutions":3}
{"run":"filter","operation":"delivery_loaded_new","tasks":1000,"ms":[9.457,9.005,9.252,8.312,7.848],"selects":1,"vm_k":14,"resolutions":3}
{"run":"filter","operation":"delivery_cold_old","tasks":2000,"ms":[19.509,20.584,20.791,20.472,21.47],"selects":5,"vm_k":28,"resolutions":4}
{"run":"filter","operation":"delivery_cold_new","tasks":2000,"ms":[16.791,19.046,18.464,18.331,18.376],"selects":5,"vm_k":28,"resolutions":4}
{"run":"filter","operation":"delivery_loaded_old","tasks":2000,"ms":[14.306,14.077,14.206,15.263,14.199],"selects":1,"vm_k":28,"resolutions":3}
{"run":"filter","operation":"delivery_loaded_new","tasks":2000,"ms":[11.195,11.502,11.11,10.628,13.754],"selects":1,"vm_k":28,"resolutions":3}
{"run":"filter","operation":"delivery_cold_old","tasks":4000,"ms":[32.306,26.589,26.172,26.184,26.413],"selects":5,"vm_k":56,"resolutions":4}
{"run":"filter","operation":"delivery_cold_new","tasks":4000,"ms":[22.875,22.83,22.574,23.165,22.85],"selects":5,"vm_k":56,"resolutions":4}
{"run":"filter","operation":"delivery_loaded_old","tasks":4000,"ms":[34.489,35.517,34.988,33.279,36.897],"selects":1,"vm_k":56,"resolutions":3}
{"run":"filter","operation":"delivery_loaded_new","tasks":4000,"ms":[24.622,30.237,29.738,29.22,27.998],"selects":1,"vm_k":56,"resolutions":3}
{"run":"snapshot","operation":"delivery_cold_old","tasks":500,"ms":[6.08,5.771,6.323,6.44,6.496],"selects":5,"vm_k":5,"resolutions":4}
{"run":"snapshot","operation":"delivery_cold_new","tasks":500,"ms":[6.585,7.155,6.603,6.421,6.058],"selects":5,"vm_k":5,"resolutions":4}
{"run":"snapshot","operation":"delivery_loaded_old","tasks":500,"ms":[2.808,2.801,2.949,2.655,2.903],"selects":1,"vm_k":5,"resolutions":3}
{"run":"snapshot","operation":"delivery_loaded_new","tasks":500,"ms":[2.748,3.086,3.043,2.946,2.486],"selects":1,"vm_k":5,"resolutions":3}
{"run":"snapshot","operation":"delivery_cold_old","tasks":1000,"ms":[7.474,7.304,7.493,7.357,7.492],"selects":5,"vm_k":10,"resolutions":4}
{"run":"snapshot","operation":"delivery_cold_new","tasks":1000,"ms":[7.973,22.153,7.535,7.662,7.575],"selects":5,"vm_k":10,"resolutions":4}
{"run":"snapshot","operation":"delivery_loaded_old","tasks":1000,"ms":[3.884,3.626,3.646,3.646,3.665],"selects":1,"vm_k":10,"resolutions":3}
{"run":"snapshot","operation":"delivery_loaded_new","tasks":1000,"ms":[3.694,3.646,3.802,3.67,3.747],"selects":1,"vm_k":10,"resolutions":3}
{"run":"snapshot","operation":"delivery_cold_old","tasks":2000,"ms":[14.224,12.76,12.081,14.214,11.392],"selects":5,"vm_k":20,"resolutions":4}
{"run":"snapshot","operation":"delivery_cold_new","tasks":2000,"ms":[12.459,11.473,13.14,11.449,14.021],"selects":5,"vm_k":20,"resolutions":4}
{"run":"snapshot","operation":"delivery_loaded_old","tasks":2000,"ms":[6.571,6.429,6.753,10.175,7.262],"selects":1,"vm_k":20,"resolutions":3}
{"run":"snapshot","operation":"delivery_loaded_new","tasks":2000,"ms":[6.958,6.916,6.523,6.717,6.27],"selects":1,"vm_k":20,"resolutions":3}
{"run":"snapshot","operation":"delivery_cold_old","tasks":4000,"ms":[19.656,19.602,19.287,19.474,44.565],"selects":5,"vm_k":40,"resolutions":4}
{"run":"snapshot","operation":"delivery_cold_new","tasks":4000,"ms":[19.973,20.168,20.526,20.524,19.831],"selects":5,"vm_k":40,"resolutions":4}
{"run":"snapshot","operation":"delivery_loaded_old","tasks":4000,"ms":[11.537,11.271,11.62,11.89,11.955],"selects":1,"vm_k":40,"resolutions":3}
{"run":"snapshot","operation":"delivery_loaded_new","tasks":4000,"ms":[42.032,12.427,11.547,11.719,12.015],"selects":1,"vm_k":40,"resolutions":3}
{"run":"ab-new","operation":"delivery_cold_old","tasks":4000,"ms":[17.024,31.38,16.823,16.677,16.624,23.23,47.924,27.969,27.175,26.856],"selects":5,"vm_k":40,"resolutions":4}
{"run":"ab-new","operation":"delivery_cold_new","tasks":4000,"ms":[16.903,16.783,16.466,16.549,16.433,20.779,21.695,23.759,23.926,22.358],"selects":5,"vm_k":40,"resolutions":4}
{"run":"ab-new","operation":"delivery_loaded_old","tasks":4000,"ms":[11.983,11.309,11.426,11.048,10.685,15.514,13.915,12.494,13.073,15.617],"selects":1,"vm_k":40,"resolutions":3}
{"run":"ab-new","operation":"delivery_loaded_new","tasks":4000,"ms":[11.513,11.391,11.651,11.526,11.29,12.122,14.655,16.81,14.886,14.554],"selects":1,"vm_k":40,"resolutions":3}
{"run":"ab-base","operation":"delivery_cold_old","tasks":4000,"ms":[626.831,629.126,622.838,621.327,637.431,608.576,619.344,619.35,613.057,617.211],"selects":5,"vm_k":32,"resolutions":4003}
{"run":"ab-base","operation":"delivery_cold_new","tasks":4000,"ms":[14.788,15.818,15.105,15.489,15.614,26.306,27.977,27.073,29.459,31.061],"selects":5,"vm_k":32,"resolutions":4}
{"run":"ab-base","operation":"delivery_loaded_old","tasks":4000,"ms":[634.679,835.435,757.073,850.556,653.866,612.491,612.437,611.175,607.807,613.988],"selects":1,"vm_k":32,"resolutions":4002}
{"run":"ab-base","operation":"delivery_loaded_new","tasks":4000,"ms":[34.996,31.857,31.448,28.82,28.701,24.217,24.479,24.383,24.384,24.692],"selects":1,"vm_k":32,"resolutions":3}
```

## 组合复核 · 工作根换版和未登记的上传

root_check 在每次复用批次前重新核对工作根。租约样本为一半临时件和一半尚未登记的已安装件，
另有一份必须保留的已登记文件。collect 按到期回收，recover 模拟独占启动。deletes 是全部
DELETE 语句数，含过期会话和引用各一条。before_batch 已优化对象回收，仍逐条清理租约。
batch_v1 在同批复用事务和目录同步，还会逐条删除租约，未单独计数 DELETE。new 才合并删除。
这组在其他 CPU 跑测试时采集，共享磁盘写入有波动。

```jsonl
{"run":"root_check","operation":"cleanup","tasks":100,"ms":[1571.268,1459.572,1460.107],"median_ms":1460.107,"selects":2,"version_checks":102,"prefix_resolutions":200,"commit_ms":[1346.392,1235.922,1227.147],"other_ms":224.876}
{"run":"root_check","operation":"cleanup","tasks":200,"ms":[2547.039,2095.386,2594.941],"median_ms":2547.039,"selects":2,"version_checks":202,"prefix_resolutions":400,"commit_ms":[2084.887,1686.431,2147.008],"other_ms":447.933}
{"run":"root_check","operation":"cleanup","tasks":400,"ms":[4889.664,5105.225,4816.01],"median_ms":4889.664,"selects":2,"version_checks":402,"prefix_resolutions":800,"commit_ms":[4022.865,4274.379,3963.585],"other_ms":852.425}
{"run":"base","operation":"stranded_collect","count":1,"ms":[76.955,57.778,60.93],"median_ms":60.93,"connections":3,"selects":4,"deletes":3,"commit_ms":[56.275,34.015,38.077],"fsync_count":[2,2,2]}
{"run":"base","operation":"stranded_recover","count":1,"ms":[53.118,54.999,50.211],"median_ms":53.118,"connections":5,"selects":5,"deletes":3,"commit_ms":[36.912,33.841,33.253],"fsync_count":[2,2,2]}
{"run":"base","operation":"stranded_collect","count":16,"ms":[1125.368,1070.992,1067.055],"median_ms":1070.992,"connections":18,"selects":34,"deletes":18,"commit_ms":[736.02,687.721,688.894],"fsync_count":[32,32,32]}
{"run":"base","operation":"stranded_recover","count":16,"ms":[1237.938,1227.65,1171.995],"median_ms":1227.65,"connections":20,"selects":35,"deletes":18,"commit_ms":[787.302,797.651,754.248],"fsync_count":[32,32,32]}
{"run":"base","operation":"stranded_collect","count":64,"ms":[4080.698,3713.558,4185.688],"median_ms":4080.698,"connections":66,"selects":130,"deletes":66,"commit_ms":[2657.026,2405.658,2773.483],"fsync_count":[128,128,128]}
{"run":"base","operation":"stranded_recover","count":64,"ms":[4477.399,3761.8,4265.773],"median_ms":4265.773,"connections":68,"selects":131,"deletes":66,"commit_ms":[2958.163,2428.626,2799.29],"fsync_count":[128,128,128]}
{"run":"base","operation":"stranded_collect","count":129,"ms":[7142.978,6713.997,6486.292],"median_ms":6713.997,"connections":131,"selects":260,"deletes":131,"commit_ms":[4511.076,4294.865,4068.209],"fsync_count":[258,258,258]}
{"run":"base","operation":"stranded_recover","count":129,"ms":[6656.996,6116.503,6044.175],"median_ms":6116.503,"connections":133,"selects":261,"deletes":131,"commit_ms":[4170.234,3905.867,3804.558],"fsync_count":[258,258,258]}
{"run":"before_batch","operation":"stranded_collect","count":1,"ms":[54.163,70.592,56.887],"median_ms":56.887,"connections":3,"selects":4,"deletes":3,"commit_ms":[35.798,49.921,34.961],"fsync_count":[2,2,2]}
{"run":"before_batch","operation":"stranded_recover","count":1,"ms":[56.547,64.175,53.503],"median_ms":56.547,"connections":5,"selects":5,"deletes":3,"commit_ms":[38.807,41.661,37.064],"fsync_count":[2,2,2]}
{"run":"before_batch","operation":"stranded_collect","count":16,"ms":[891.611,861.544,715.077],"median_ms":861.544,"connections":18,"selects":34,"deletes":18,"commit_ms":[555.594,569.286,447.054],"fsync_count":[32,32,32]}
{"run":"before_batch","operation":"stranded_recover","count":16,"ms":[800.201,802.203,640.273],"median_ms":800.201,"connections":20,"selects":35,"deletes":18,"commit_ms":[532.257,527.435,396.848],"fsync_count":[32,32,32]}
{"run":"before_batch","operation":"stranded_collect","count":64,"ms":[3500.117,2968.481,3802.988],"median_ms":3500.117,"connections":66,"selects":130,"deletes":66,"commit_ms":[2199.487,1831.064,2384.466],"fsync_count":[128,128,128]}
{"run":"before_batch","operation":"stranded_recover","count":64,"ms":[3011.242,3879.862,4024.978],"median_ms":3879.862,"connections":68,"selects":131,"deletes":66,"commit_ms":[1959.218,2426.632,2554.959],"fsync_count":[128,128,128]}
{"run":"before_batch","operation":"stranded_collect","count":129,"ms":[6891.076,6686.395,7696.019],"median_ms":6891.076,"connections":131,"selects":260,"deletes":131,"commit_ms":[4379.048,4336.418,4823.369],"fsync_count":[258,258,258]}
{"run":"before_batch","operation":"stranded_recover","count":129,"ms":[8771.62,9828.072,9044.34],"median_ms":9044.34,"connections":133,"selects":261,"deletes":131,"commit_ms":[5693.834,6404.433,5815.604],"fsync_count":[258,258,258]}
{"run":"batch_v1","operation":"stranded_collect","count":1,"ms":[42.712,33.676,84.987],"median_ms":42.712,"connections":3,"selects":3,"commit_ms":[29.016,19.99,71.203],"fsync_count":[2,2,2]}
{"run":"batch_v1","operation":"stranded_recover","count":1,"ms":[39.929,35.236,33.619],"median_ms":35.236,"connections":5,"selects":4,"commit_ms":[25.853,23.108,19.989],"fsync_count":[2,2,2]}
{"run":"batch_v1","operation":"stranded_collect","count":16,"ms":[101.962,58.377,70.923],"median_ms":70.923,"connections":3,"selects":3,"commit_ms":[37.704,31.673,49.041],"fsync_count":[2,2,2]}
{"run":"batch_v1","operation":"stranded_recover","count":16,"ms":[57.281,110.605,60.134],"median_ms":60.134,"connections":5,"selects":4,"commit_ms":[27.145,88.239,38.777],"fsync_count":[2,2,2]}
{"run":"batch_v1","operation":"stranded_collect","count":64,"ms":[45.562,53.321,37.817],"median_ms":45.562,"connections":3,"selects":3,"commit_ms":[22.037,28.64,18.696],"fsync_count":[2,2,2]}
{"run":"batch_v1","operation":"stranded_recover","count":64,"ms":[123.864,59.42,53.877],"median_ms":59.42,"connections":5,"selects":4,"commit_ms":[87.818,26.989,25.804],"fsync_count":[2,2,2]}
{"run":"batch_v1","operation":"stranded_collect","count":129,"ms":[117.868,102.705,128.89],"median_ms":117.868,"connections":4,"selects":4,"commit_ms":[70.523,53.458,66.506],"fsync_count":[4,4,4]}
{"run":"batch_v1","operation":"stranded_recover","count":129,"ms":[176.056,136.869,118.593],"median_ms":136.869,"connections":6,"selects":5,"commit_ms":[77.229,44.285,61.375],"fsync_count":[4,4,4]}
{"run":"new","operation":"stranded_collect","count":1,"ms":[64.026,50.486,56.767],"median_ms":56.767,"connections":3,"selects":3,"deletes":3,"commit_ms":[39.041,35.003,36.01],"fsync_count":[2,2,2]}
{"run":"new","operation":"stranded_recover","count":1,"ms":[60.288,69.722,62.776],"median_ms":62.776,"connections":5,"selects":4,"deletes":3,"commit_ms":[41.954,44.994,33.738],"fsync_count":[2,2,2]}
{"run":"new","operation":"stranded_collect","count":16,"ms":[62.64,50.712,57.506],"median_ms":57.506,"connections":3,"selects":3,"deletes":3,"commit_ms":[45.317,34.209,35.797],"fsync_count":[2,2,2]}
{"run":"new","operation":"stranded_recover","count":16,"ms":[56.316,65.175,66.976],"median_ms":65.175,"connections":5,"selects":4,"deletes":3,"commit_ms":[39.878,42.022,47.282],"fsync_count":[2,2,2]}
{"run":"new","operation":"stranded_collect","count":64,"ms":[72.862,61.048,64.014],"median_ms":64.014,"connections":3,"selects":3,"deletes":3,"commit_ms":[40.8,35.142,35.584],"fsync_count":[2,2,2]}
{"run":"new","operation":"stranded_recover","count":64,"ms":[62.208,69.19,65.69],"median_ms":65.69,"connections":5,"selects":4,"deletes":3,"commit_ms":[35.939,39.432,35.703],"fsync_count":[2,2,2]}
{"run":"new","operation":"stranded_collect","count":129,"ms":[203.852,210.463,174.984],"median_ms":203.852,"connections":4,"selects":4,"deletes":4,"commit_ms":[102.601,133.406,105.549],"fsync_count":[4,4,4]}
{"run":"new","operation":"stranded_recover","count":129,"ms":[160.47,131.024,131.039],"median_ms":131.039,"connections":6,"selects":5,"deletes":4,"commit_ms":[85.369,67.399,68.383],"fsync_count":[4,4,4]}
```

## 租约复跑

停止全量测试后，按基线、候选、候选、基线的顺序复测。每次重建相同的临时文件库，
每版各六个计时样本，SQL 及连接数另跑一次。单件结果也一并保留。

```jsonl
{"run":"base1","operation":"stranded_collect","count":1,"ms":[38.393,44.74,31.857],"median_ms":38.393,"connections":3,"selects":4,"deletes":3,"commit_ms":[25.934,32.053,24.91],"fsync_count":[2,2,2]}
{"run":"base1","operation":"stranded_recover","count":1,"ms":[50.24,39.252,33.129],"median_ms":39.252,"connections":5,"selects":5,"deletes":3,"commit_ms":[34.018,27.042,24.916],"fsync_count":[2,2,2]}
{"run":"base1","operation":"stranded_collect","count":16,"ms":[796.504,816.908,912.201],"median_ms":816.908,"connections":18,"selects":34,"deletes":18,"commit_ms":[511.947,564.026,586.061],"fsync_count":[32,32,32]}
{"run":"base1","operation":"stranded_recover","count":16,"ms":[726.669,590.692,763.955],"median_ms":726.669,"connections":20,"selects":35,"deletes":18,"commit_ms":[492.917,403.678,502.76],"fsync_count":[32,32,32]}
{"run":"base1","operation":"stranded_collect","count":64,"ms":[4517.358,4376.707,3794.785],"median_ms":4376.707,"connections":66,"selects":130,"deletes":66,"commit_ms":[2896.99,2736.893,2433.252],"fsync_count":[128,128,128]}
{"run":"base1","operation":"stranded_recover","count":64,"ms":[3570.666,4257.251,3881.577],"median_ms":3881.577,"connections":68,"selects":131,"deletes":66,"commit_ms":[2376.416,2704.908,2515.309],"fsync_count":[128,128,128]}
{"run":"base1","operation":"stranded_collect","count":129,"ms":[10091.091,10110.739,10286.088],"median_ms":10110.739,"connections":131,"selects":260,"deletes":131,"commit_ms":[6741.935,6449.385,6545.065],"fsync_count":[258,258,258]}
{"run":"base1","operation":"stranded_recover","count":129,"ms":[8759.21,9279.218,9836.639],"median_ms":9279.218,"connections":133,"selects":261,"deletes":131,"commit_ms":[5698.727,5839.151,6376.582],"fsync_count":[258,258,258]}
{"run":"new1","operation":"stranded_collect","count":1,"ms":[67.568,94.073,73.303],"median_ms":73.303,"connections":3,"selects":3,"deletes":3,"commit_ms":[49.878,70.231,52.072],"fsync_count":[2,2,2]}
{"run":"new1","operation":"stranded_recover","count":1,"ms":[75.787,66.76,67.753],"median_ms":67.753,"connections":5,"selects":4,"deletes":3,"commit_ms":[44.773,44.979,45.977],"fsync_count":[2,2,2]}
{"run":"new1","operation":"stranded_collect","count":16,"ms":[73.509,83.214,77.164],"median_ms":77.164,"connections":3,"selects":3,"deletes":3,"commit_ms":[51.098,62.725,48.776],"fsync_count":[2,2,2]}
{"run":"new1","operation":"stranded_recover","count":16,"ms":[79.821,70.836,86.015],"median_ms":79.821,"connections":5,"selects":4,"deletes":3,"commit_ms":[50.906,40.67,55.596],"fsync_count":[2,2,2]}
{"run":"new1","operation":"stranded_collect","count":64,"ms":[69.092,78.349,71.505],"median_ms":71.505,"connections":3,"selects":3,"deletes":3,"commit_ms":[39.409,45.904,36.636],"fsync_count":[2,2,2]}
{"run":"new1","operation":"stranded_recover","count":64,"ms":[82.686,88.25,79.005],"median_ms":82.686,"connections":5,"selects":4,"deletes":3,"commit_ms":[50.614,44.553,43.64],"fsync_count":[2,2,2]}
{"run":"new1","operation":"stranded_collect","count":129,"ms":[248.946,204.138,170.168],"median_ms":204.138,"connections":4,"selects":4,"deletes":4,"commit_ms":[173.841,140.011,106.035],"fsync_count":[4,4,4]}
{"run":"new1","operation":"stranded_recover","count":129,"ms":[175.537,477.615,163.95],"median_ms":175.537,"connections":6,"selects":5,"deletes":4,"commit_ms":[111.226,79.8,89.566],"fsync_count":[4,4,4]}
{"run":"new2","operation":"stranded_collect","count":1,"ms":[58.964,186.65,70.726],"median_ms":70.726,"connections":3,"selects":3,"deletes":3,"commit_ms":[36.976,117.713,49.969],"fsync_count":[2,2,2]}
{"run":"new2","operation":"stranded_recover","count":1,"ms":[53.316,95.992,61.422],"median_ms":61.422,"connections":5,"selects":4,"deletes":3,"commit_ms":[30.042,41.073,43.757],"fsync_count":[2,2,2]}
{"run":"new2","operation":"stranded_collect","count":16,"ms":[86.837,76.867,87.361],"median_ms":86.837,"connections":3,"selects":3,"deletes":3,"commit_ms":[57.385,51.168,58.344],"fsync_count":[2,2,2]}
{"run":"new2","operation":"stranded_recover","count":16,"ms":[91.731,83.855,72.14],"median_ms":83.855,"connections":5,"selects":4,"deletes":3,"commit_ms":[63.313,50.979,48.142],"fsync_count":[2,2,2]}
{"run":"new2","operation":"stranded_collect","count":64,"ms":[89.898,61.747,93.361],"median_ms":89.898,"connections":3,"selects":3,"deletes":3,"commit_ms":[44.426,35.835,55.65],"fsync_count":[2,2,2]}
{"run":"new2","operation":"stranded_recover","count":64,"ms":[83.677,66.62,78.705],"median_ms":78.705,"connections":5,"selects":4,"deletes":3,"commit_ms":[50.279,35.52,42.58],"fsync_count":[2,2,2]}
{"run":"new2","operation":"stranded_collect","count":129,"ms":[173.408,173.452,163.565],"median_ms":173.408,"connections":4,"selects":4,"deletes":4,"commit_ms":[103.836,97.119,92.377],"fsync_count":[4,4,4]}
{"run":"new2","operation":"stranded_recover","count":129,"ms":[176.058,148.117,157.698],"median_ms":157.698,"connections":6,"selects":5,"deletes":4,"commit_ms":[94.646,80.517,93.721],"fsync_count":[4,4,4]}
{"run":"base2","operation":"stranded_collect","count":1,"ms":[77.741,74.746,73.83],"median_ms":74.746,"connections":3,"selects":4,"deletes":3,"commit_ms":[46.999,53.083,52.456],"fsync_count":[2,2,2]}
{"run":"base2","operation":"stranded_recover","count":1,"ms":[56.09,70.207,70.145],"median_ms":70.145,"connections":5,"selects":5,"deletes":3,"commit_ms":[39.017,42.942,42.918],"fsync_count":[2,2,2]}
{"run":"base2","operation":"stranded_collect","count":16,"ms":[1527.735,1166.043,1060.111],"median_ms":1166.043,"connections":18,"selects":34,"deletes":18,"commit_ms":[904.492,718.821,697.831],"fsync_count":[32,32,32]}
{"run":"base2","operation":"stranded_recover","count":16,"ms":[1557.874,1519.209,1279.433],"median_ms":1519.209,"connections":20,"selects":35,"deletes":18,"commit_ms":[964.33,1037.597,842.308],"fsync_count":[32,32,32]}
{"run":"base2","operation":"stranded_collect","count":64,"ms":[4890.189,5169.054,4549.843],"median_ms":4890.189,"connections":66,"selects":130,"deletes":66,"commit_ms":[3147.162,3613.549,3003.893],"fsync_count":[128,128,128]}
{"run":"base2","operation":"stranded_recover","count":64,"ms":[4332.763,5902.832,5210.983],"median_ms":5210.983,"connections":68,"selects":131,"deletes":66,"commit_ms":[2798.644,3187.936,3417.328],"fsync_count":[128,128,128]}
{"run":"base2","operation":"stranded_collect","count":129,"ms":[7994.992,8162.222,8292.81],"median_ms":8162.222,"connections":131,"selects":260,"deletes":131,"commit_ms":[5196.441,5317.031,5421.201],"fsync_count":[258,258,258]}
{"run":"base2","operation":"stranded_recover","count":129,"ms":[8928.244,11176.364,12309.715],"median_ms":11176.364,"connections":133,"selects":261,"deletes":131,"commit_ms":[5823.87,7357.371,8268.385],"fsync_count":[258,258,258]}
```

单件启动另外按候选、基线、基线、候选，每组 12 次。增加进程 CPU、显式目录同步计时，
把额外的 SQL 准备成本和提交等待分开。

```jsonl
{"run":"new1","operation":"stranded_collect","count":1,"ms":[91.468,107.9,78.138,86.106,101.784,78.822,80.934,94.11,70.522,178.608,68.089,68.617],"median_ms":83.52,"connections":3,"selects":3,"deletes":3,"cpu_ms":[5.129,4.893,5.165,4.462,5.194,7.577,5.007,5.175,4.447,4.005,4.457,4.404],"commit_ms":[55.915,82.064,52.75,62.632,76.542,56.09,58.766,51.976,44.887,156.859,44.846,49.867],"fsync_ms":[31.626,22.185,21.405,19.998,21.284,16.184,18.419,38.147,22.186,18.632,19.767,15.222],"fsync_count":[2,2,2,2,2,2,2,2,2,2,2,2]}
{"run":"new1","operation":"stranded_recover","count":1,"ms":[134.41,94.587,247.281,85.289,106.252,102.841,73.426,84.094,80.741,84.828,99.351,99.767],"median_ms":96.969,"connections":5,"selects":4,"deletes":3,"cpu_ms":[5.071,5.454,6.693,5.732,5.729,6.113,5.613,6.037,6.624,6.08,8.137,4.846],"commit_ms":[90.389,59.831,213.076,60.047,61.091,72.198,46.446,55.884,54.912,56.198,65.012,64.488],"fsync_ms":[40.028,30.149,28.397,20.657,40.697,25.635,22.641,23.235,20.262,23.673,27.24,31.397],"fsync_count":[2,2,2,2,2,2,2,2,2,2,2,2]}
{"run":"base1","operation":"stranded_collect","count":1,"ms":[89.411,85.462,108.778,103.123,89.047,104.757,122.498,174.809,89.138,101.661,89.411,92.863],"median_ms":97.262,"connections":3,"selects":4,"deletes":3,"cpu_ms":[4.638,4.066,4.596,4.165,2.988,4.075,4.273,4.488,4.386,3.531,5.03,4.297],"commit_ms":[59.439,61.391,69.032,68.884,61.636,69.302,82.775,148.284,54.084,66.087,54.38,59.171],"fsync_ms":[26.414,21.129,36.313,31.027,25.159,32.555,36.628,23.2,31.818,32.954,31.292,30.5],"fsync_count":[2,2,2,2,2,2,2,2,2,2,2,2]}
{"run":"base1","operation":"stranded_recover","count":1,"ms":[88.72,79.631,81.592,96.17,91.931,98.993,90.974,73.332,95.292,94.779,71.114,84.588],"median_ms":89.847,"connections":5,"selects":5,"deletes":3,"cpu_ms":[5.448,5.962,5.421,5.681,6.074,5.682,5.6,4.903,5.912,4.388,4.673,5.422],"commit_ms":[53.014,52.983,51.852,58.057,57.712,78.799,54.786,50.164,63.195,73.978,50.958,53.868],"fsync_ms":[31.382,21.727,25.507,31.574,29.215,15.629,31.659,19.127,27.138,17.308,16.483,26.155],"fsync_count":[2,2,2,2,2,2,2,2,2,2,2,2]}
{"run":"base2","operation":"stranded_collect","count":1,"ms":[86.209,97.152,64.268,99.422,106.682,101.76,172.091,103.844,81.803,79.974,73.783,70.675],"median_ms":91.681,"connections":3,"selects":4,"deletes":3,"cpu_ms":[4.666,3.787,2.91,3.07,3.623,3.833,3.652,3.176,4.177,4.165,5.141,4.523],"commit_ms":[51.789,68.716,46.95,54.482,67.018,65.305,82.732,75.036,56.159,50.476,44.813,42.074],"fsync_ms":[30.946,25.738,15.005,42.668,36.853,33.678,86.575,26.403,22.591,26.384,24.995,25.071],"fsync_count":[2,2,2,2,2,2,2,2,2,2,2,2]}
{"run":"base2","operation":"stranded_recover","count":1,"ms":[68.279,67.908,73.636,68.937,59.945,84.41,82.695,77.562,65.358,64.353,68.324,68.232],"median_ms":68.301,"connections":5,"selects":5,"deletes":3,"cpu_ms":[5.78,4.49,4.273,5.292,4.705,5.886,6.234,5.656,5.819,5.182,5.342,5.809],"commit_ms":[44.906,41.929,53.492,43.957,35.79,59.495,46.948,42.652,43.165,42.965,39.693,49.675],"fsync_ms":[18.526,22.342,16.72,20.693,20.252,19.719,30.22,24.882,17.026,16.904,22.003,13.804],"fsync_count":[2,2,2,2,2,2,2,2,2,2,2,2]}
{"run":"new2","operation":"stranded_collect","count":1,"ms":[79.478,85.498,87.394,86.621,107.242,83.579,87.409,86.962,75.933,79.261,71.651,58.357],"median_ms":84.538,"connections":3,"selects":3,"deletes":3,"cpu_ms":[3.269,4.123,4.383,3.455,3.685,3.613,4.196,4.492,5.158,4.587,5.038,4.332],"commit_ms":[59.199,62.055,51.795,56.91,77.025,56.928,63.005,60.992,37.189,51.326,48.64,40.812],"fsync_ms":[17.729,20.395,32.01,27.067,27.322,23.819,21.173,22.077,34.961,24.03,19.692,13.982],"fsync_count":[2,2,2,2,2,2,2,2,2,2,2,2]}
{"run":"new2","operation":"stranded_recover","count":1,"ms":[56.703,56.962,64.097,63.594,61.503,63.481,66.801,94.877,114.433,77.809,65.91,69.502],"median_ms":65.003,"connections":5,"selects":4,"deletes":3,"cpu_ms":[6.141,6.482,6.25,6.372,5.571,4.57,4.495,4.658,4.901,5.564,4.028,3.952],"commit_ms":[37.823,38.806,41.412,39.007,38.717,45.105,46.074,62.975,81.993,57.189,45.241,47.378],"fsync_ms":[13.861,12.72,17.509,19.257,18.164,14.522,17.001,28.079,28.446,16.051,17.31,18.845],"fsync_count":[2,2,2,2,2,2,2,2,2,2,2,2]}
```

## 私密流式请求的范围登记

每页 32 行，每版每组 3 次。仅累计各页 `request_ranges` 的耗时，不包含合并、摘要校验
和模型请求。sha256 覆盖每次追加的范围及最终合并稿，基线和候选逐项相等。

```jsonl
{"case":"plain","pages":80,"base_ms":[107.6,109.38,122.06],"new_ms":[6.01,5.88,5.82],"sha256":"40ede4ff7cc3f0a2bc3721f1c97642f701b576f5976f400154c824eab1912783"}
{"case":"plain","pages":160,"base_ms":[425.0,415.85,425.48],"new_ms":[13.96,14.41,14.56],"sha256":"578955372c422adb9ca6a414b44faea163fb6513eca36d121d7a4b382c1037ba"}
{"case":"plain","pages":320,"base_ms":[1662.02,1692.72,1698.93],"new_ms":[39.02,38.2,38.16],"sha256":"8d3364ce53ae60056e475e836075358db72d45480b8a15e66144a7fe90775e18"}
{"case":"comments","pages":80,"base_ms":[147.81,140.78,140.56],"new_ms":[7.31,7.05,7.1],"sha256":"a0f6e89a3b595a33d366aa33ef593eee7d506be1a2c45833276af002ab89a3af"}
{"case":"comments","pages":160,"base_ms":[558.88,550.32,571.61],"new_ms":[16.99,17.02,16.79],"sha256":"363cbb42fc36e083a0b0b52f8e735e8523d0da17fb589bd4ba5b92a39c72eb0c"}
{"case":"comments","pages":320,"base_ms":[2242.2,2235.78,2233.9],"new_ms":[46.33,47.85,45.42],"sha256":"a299ea2e70148d2d32a9b0daf8f973162e7d39332cc62618c2ed428316bcdd83"}
{"case":"duplicate","pages":80,"base_ms":[122.12,118.34,118.71],"new_ms":[4.49,4.8,4.66],"sha256":"0227a9e40ff8e47da8012928409081c1dd471454373504641fe8bc7ffb3d763a"}
{"case":"duplicate","pages":160,"base_ms":[475.07,487.12,468.91],"new_ms":[9.0,9.01,8.79],"sha256":"2e1bc39ecdc6969f0040753f6f551af7647dc2829fb19798eab385d7feb6b026"}
{"case":"duplicate","pages":320,"base_ms":[1867.04,1861.38,1862.69],"new_ms":[18.64,17.95,18.2],"sha256":"ce00f0dd3c8d3fca8dbf6dd5f21a0b9901e43551ed6901f66d52993b49149b18"}
{"case":"mention","pages":80,"base_ms":[113.6,114.19,114.15],"new_ms":[21.05,20.41,20.4],"sha256":"f51688d8bd84b57deceff0bd6a2da0538bea8a3145aa15c126d9d5f5c5acd3bc"}
{"case":"mention","pages":160,"base_ms":[443.18,443.23,440.43],"new_ms":[72.79,74.13,73.96],"sha256":"a73eb2ece19c84e3ea93309704249113f6040350fba9b4156acb6eaee58d35c9"}
{"case":"mention","pages":320,"base_ms":[1737.22,1736.71,1738.3],"new_ms":[279.97,272.32,269.79],"sha256":"3cea48ace776775ba39422e2ddd229a924611ac3e1354818e1324b181bee810a"}
```
