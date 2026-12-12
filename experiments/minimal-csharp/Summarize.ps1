param([Parameter(Mandatory=$true)][string]$RunDirectory)
$ErrorActionPreference='Stop'
$reportPath=Join-Path $RunDirectory 'results.json'
$probeReport=Get-Content -LiteralPath $reportPath -Raw | ConvertFrom-Json
$probeContext=$probeReport.context
$lines=[System.Collections.Generic.List[string]]::new()
$lines.Add('# 最小 C# 隔离性能测试')
$lines.Add('')
$lines.Add("相机：$($probeContext.source)；尺寸：$($probeContext.width) × $($probeContext.height)；厂商 GUI：$($probeContext.vendor_gui)。")
$lines.Add("固定曝光：$($probeContext.exposure_setting_native) $($probeContext.exposure_units)；AutoX：$($probeContext.auto_x_during_test)。")
$stableText=if($null -ne $probeContext.settings_stable_at_end){[string]$probeContext.settings_stable_at_end}else{'未单独记录；请查逐档核对及命令回执'}
$lines.Add("完成状态：$($probeContext.status)；最终设置稳定：$stableText；退出恢复曝光及AutoX：$($probeContext.restored)。")
$lines.Add('')
$lines.Add('每档暖机与测量时长见表。下列FPS是窗口内完成的回调数，不是经验证的硬件曝光帧率，也不是屏幕显示帧率。每档分别列出，未将不同阶段的P95相加。')
$lines.Add('')
$lines.Add('| 标签 / 轮次 | 实际尺寸 | 暖机/测量 s | 档位 | 事件/秒 | 完成/秒 | getter P50/P95 ms | 回调 P50/P95 ms | Python复制 P50 ms | 完成间隔 P50/P95 ms |')
$lines.Add('|---|---|---:|---|---:|---:|---:|---:|---:|---:|')
function Get-Percentile($values,[double]$quantile) {
    $sorted=@($values | Sort-Object)
    if(-not $sorted.Count){return 0}
    $index=($sorted.Count-1)*$quantile
    $first=[int][Math]::Floor($index)
    $last=[int][Math]::Ceiling($index)
    return $sorted[$first]+($sorted[$last]-$sorted[$first])*($index-$first)
}
$stageIndex=0
foreach($stage in $probeReport.stages) {
    $stageIndex++
    $sampleFile=Join-Path $RunDirectory ("samples-{0}-{1}-{2}.json" -f $stage.round,$stageIndex,$stage.mode)
    $samples=@(Get-Content -LiteralPath $sampleFile -Raw | ConvertFrom-Json)
    $gaps=@(for($sampleIndex=1;$sampleIndex -lt $samples.Count;$sampleIndex++) {
        ($samples[$sampleIndex].Finished-$samples[$sampleIndex-1].Finished)*1000.0/$probeContext.stopwatch_frequency
    })
    $gap50=Get-Percentile $gaps .5
    $gap95=Get-Percentile $gaps .95
    $stageWidth=if($stage.width){$stage.width}else{$probeContext.width}
    $stageHeight=if($stage.height){$stage.height}else{$probeContext.height}
    $pythonMs=if($stage.python){'{0:F2}' -f $stage.python.owned_copy_ms.p50}else{'—'}
    $lines.Add(('| {0} / {1} | {2}×{3} | {4}/{5} | {6} | {7:F2} | {8:F2} | {9:F2}/{10:F2} | {11:F2}/{12:F2} | {13} | {14:F2}/{15:F2} |' -f $stage.label,$stage.round,$stageWidth,$stageHeight,$stage.warmup_seconds,$stage.measure_seconds,$stage.mode,$stage.event_fps,$stage.completed_fps,$stage.getter_ms.p50,$stage.getter_ms.p95,$stage.callback_ms.p50,$stage.callback_ms.p95,$pythonMs,$gap50,$gap95))
}
$lines.Add('')
$lines.Add('raw_get/copy 使用厂商 FrameData；double_get/copy 使用厂商 DoubleData。raw_copy_cast* 是 int32 到 double 的本地精确类型转换成本，不代表归一化的厂商 DoubleData 数值。raw_shm* 直接将int32写入共享内存，仅作预览实验。Python仅在带_python后缀的档位启动；所有档位均无本项目界面、无拟合、无原图保存，厂商GUI状态见报告顶部。')
$lines.Add('')
$pythonStages=@($probeReport.stages | Where-Object {$null -ne $_.python})
$valid=($pythonStages | ForEach-Object {$_.python.valid_copies} | Measure-Object -Sum).Sum
$invalid=($pythonStages | ForEach-Object {$_.python.invalid_or_replaced} | Measure-Object -Sum).Sum
$lines.Add("Python有效复制包合计：$valid；被替换或未通过校验：$invalid。")
$lines.Add('')
$lines.Add('完成间隔由相邻C#回调完成时间戳计算，含厂商处理、读取、事件及系统调度等待，不能单独归因于USB、CCD读出或某个厂商内部函数。它不是曝光到显示延迟。平均超过20 FPS也不代表所有完成间隔均小于50 ms。')
$summaryPath=Join-Path $RunDirectory 'summary.md'
$lines | Set-Content -LiteralPath $summaryPath -Encoding utf8
Write-Output $summaryPath
