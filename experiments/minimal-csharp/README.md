# 隔离的 C# CCD 性能对照

独立的 .NET Framework 4.8 x64 控制台程序，直接使用本机 BeamMic 公开类型和 `ResultsPriorityFrame`；不引用 beamic pro、生产桥接、Qt 或拟合代码。不分发或复制厂商 DLL。编译时可用 `-p:BeamMicDirectory=...` 指定合法安装位置。

测试需要先正常退出其他相机预览及桥接，以免并行采集影响结果。程序只关闭自己创建的命名厂商实例，`showGUI=false`。不创建图像窗口，也不保存原图。保持全幅、采集增益、黑电平等设置；临时关闭 AutoX 并将曝光固定为设备最小值，退出时回读恢复原曝光及 AutoX。没有光斑可测吞吐，但不能用于定位或饱和验收。

## 编译与运行

在仓库根目录 PowerShell 中：

```powershell
. .\.tools\dev-env.ps1
dotnet restore experiments\minimal-csharp\MinimalCcdProbe.csproj --configfile experiments\minimal-csharp\NuGet.Config
dotnet build experiments\minimal-csharp\MinimalCcdProbe.csproj -c Release --no-restore
& .\experiments\minimal-csharp\bin\Release\net48\MinimalCcdProbe.exe --self-test
& .\experiments\minimal-csharp\bin\Release\net48\MinimalCcdProbe.exe --list --output D:\beamic-private\discovery
```

NuGet.Config 禁止联网；示例还原依赖已部署在 `.tools\nuget` 中的 Framework 引用包。新机器需先正常安装该引用包。

将发现结果中完整相机名称传给 `--source`，为每次实验选一个新的输出目录：

```powershell
& .\experiments\minimal-csharp\bin\Release\net48\MinimalCcdProbe.exe --source '完整相机名称' --output D:\beamic-private\new-isolation-run --seconds 20 --warmup 3 --repeats 2 --python D:\beamic_pro\.venv\Scripts\python.exe --receiver D:\beamic_pro\experiments\minimal-csharp\receiver.py
```

不传 `--python` 就完全不启动 Python。只在最后的 `*_python` 档启动独立接收器，不使用原项目 Python 模块；该接收器只映射并复制全幅 float64 数组、校验序列及3个像元，不显示/拟合/保存图像。

## 档位和计时口径

| 档位 | 回调内执行的工作 |
|---|---|
| events | 仅通知计数和本地计时，无 SDK 属性或数组读取 |
| raw_get | `FrameData` 数组 getter 恰好1次，无额外复制 |
| raw_copy | 同上，随后 Clone 到自有 int32 数组 |
| double_get | `DoubleData` 数组 getter 恰好1次，无额外复制 |
| double_copy | 同上，随后 Clone 到自有 float64 数组 |
| raw_copy_cast | FrameData getter1次、自有复制、本地 int32→double 转换 |
| raw_copy_cast_shm | 同上，再写入3槽共享内存 |
| raw_copy_cast_shm_python | 同上，再通知独立 Python 接收器进行全图复制 |

每轮前后各测一次 events。第2轮将中间档位反序运行。每档先暖机再统计；暖机及数组长度发现、实例启动、序列化报告、Python 启动均不在测量窗口。源在各档之间保持运行，未人为限制到20 FPS。阶段之间等前一回调退出，再创建/释放资源。没有 SDK 属性轮询或 Python 存在于纯事件档。

每档开始前、结束后读取相机来源、AutoX及曝光/增益/黑电平并与初始固定设置比较，这些读取在计时窗口之外。若其他实例改变设置则立即终止，并标记 `failed_settings_changed`；仅 `status=complete`、各档 `settings_unchanged=true` 且最终设置稳定的运行可作为完整对照。`restored=true` 单独表示退出时曝光及AutoX恢复成功，不能替代测试有效性检查。

`getter_ms` 只包围一次 SDK getter，`owned_copy_ms` 只包围 Clone。原始数组在完成使用前保持存活；没有逐像素 SDK getter。各档输出 P50/P95/P99、GC计数、事件数、完成数及失败/忙碌跳过数。`event_fps` 是测量窗口内通知数/秒；`completed_fps` 只计在该窗口内完成的回调；晚完成的在耗时统计中保留。Python 吞吐按窗口内开始的生产者包统计，允许窗口结束后的有界排空，单独报告替换或校验失败。GC计数包含该档暖机。

`raw_copy_cast*` 仅将 int32 精确转换为 double，用于隔离转换和传输成本，**不等同于厂商归一化 DoubleData 的单位**。实际 DoubleData 性能由独立 double_get/copy 档给出。本实验不声称验证硬件新曝光身份、连续无丢帧或计量有效性，也不据此认定必须绕过 BeamMic。

运行结果保存在本机目录的 `context.json`、`results.json` 及分档 `samples-*.json`；不含原图。先看纯事件率，再比较 raw_get/double_get 与后续各层，不能直接相加不同档的 P95，也不能将不同相机/曝光或不同运行负载的数据当成严格A/B。

可在实验结束后运行 `Summarize.ps1 -RunDirectory <本次输出目录>` 生成可读表格，原始JSON和逐回调时间戳仍保留。

## Binning 与精简传输对照

`--modes` 可指定要测的档位；新增 `raw_shm` / `raw_shm_python` 仅在回调内将本次getter返回的int32数组直接复制进带序列保护的共享内存，不做额外int32 Clone或全图double转换。接收器按明确的`<i4`读取并自有复制。这个路径用于预览吞吐实验，不代表已经验证厂商回调一致性或归一化数值语义；正式测量仍需原有数据契约与验证。

`--session` 创建可控的独立厂商实例；需要手动选择格式时才加`--show-gui`。开始前通过公开SaveSetup保存`original.bgSetup`，并读取Blooming Correction、平均/累加及Ultracal状态。控制器在输出目录等待`command.json`，每条命令必须具有递增整数`id`，回复写入`reply-<id>.json`。支持：

- `status`、`pause`、`refresh`：读状态、停采集、启动并等待3个事件后读取实际尺寸。
- `save_setup` / `load_setup`，附加`name`：仅使用本输出目录中的厂商原生`.bgSetup`文件；不编辑其内部内容。
- `fix_settings`：格式切换后停止采集、关闭AutoX，将本会话固定曝光/增益/黑电平重新应用，并核对处理配置；未修改Blooming Correction等处理项。
- `benchmark`，附加`label`、逗号分隔的`modes`：核对新尺寸后分档计时；每档记录标签、真实尺寸和数组长度，结束停采集。
- `quit`：汇总命令错误及最终设置核对，退出并载入原配置，采集短序列验证原尺寸，再恢复原配置、最初回读的曝光/增益/黑电平及AutoX；恢复尺寸不代表Ultracal重新有效，校准状态单独记录。原相机不在列表或已切换到其他相机时跳过配置恢复并明确记录失败，避免将原配置应用到另一台设备。

格式选项来自原版相机UI。只选择明确标有binning比例且保留完整视场的预设，不能把同尺寸的1×1 ROI当成binning。界面操作发生在停止采集阶段。没有公开的ROI/binning setter时，不通过私有字段或直接改写setup文件来设置。

也可用`--setup <保存的厂商配置>`在无GUI实例中加载该格式后测试。载入设置会影响多个参数，因此必须核对相同的曝光、增益、黑电平及处理配置；两个格式应在同一轮对照，不与此前其他相机/状态混用。程序结束载入其启动前保存的原配置，保留恢复读数。

切换计时包括来源在场检查、公开LoadSetup、固定设置回写以及等待3个新帧事件，不能当成单次相机曝光时间。主界面、光斑定位和正式拟合不在本程序内；即使数组交付率超过20 FPS，也不能宣称完整应用已经达到20 FPS，或据此给出包含正式测量的最小时间间隔。平均交付率和相邻回调完成间隔应一起查看。
