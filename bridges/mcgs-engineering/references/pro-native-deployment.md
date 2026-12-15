# Pro 内部工程入口的目录绑定与部署

## 源码与运行环境

按[Windows 构建步骤](../README.md)准备自有组件。下列在线流程要求已有匹配的本地运行目录、经过校验的接口资料及独立的工作目录。源码包不提供这些资料，不能把编译产物直接当作已通过现场校验的完整安装。

如需连接，请先核实授权软件、工程副本和目标实例。离线构建不需要接入现场进程。

## 实际能力与选择

inspection 的 `compiled_kinds` 是本次编译入口清单，`action_preimages` 给出所选目标完整前像和 ABI SHA；编译存在不等于当前工程/产品一定允许。对应 kind 的实现源位于 `delivery/source/sources`，字段合同以当前 Read/Prepare 校验为准，不用历史例子补默认参数。

当前界面施工包含 `control-geometry-batch` 与标准按钮的显式 paired visual 预期；不同目标集合、组/组件选择、Flow包络、单位拆分和最终回读规则集中在[在线界面施工](pro-native-ui-workflow.md)。批次不再按样本写死64项，实际消息容量仍须满足。它们复用当前工程和原生接口，不建立第二套版本环境。

| 功能 | 选择与实际合同 |
| --- | --- |
| 页面/标准与复合控件 | 当前 page ID、完整 control path/name/type、原生 owner；创建/复制/组/层/几何/属性/动画/事件和集合保留非目标旁项 |
| 策略 | 当前 block ID/name、canonical/working 模型及真实行索引；完整源码、条件/动作/触发/上下文、创建/复制/删除及 pure-sync/close；先核产品能力 |
| 数据/组/数组/报警/配方 | 当前对象 ID/name/type、完整组及消费者；合法类型转换、嵌套/数组、原生 owned 报警列表、完整配方列/矩阵及具名回读 |
| 设备 | 完整 root→child path/name/UID/owner；安装目录原厂 Add、树 CRUD、保留子树属性发现/修改、引用感知改名；H5U/McgsIoT/monidevdrv 分别按各自闭合合同 |
| 图库/语言 | 当前完整 resource/language catalog、精确 carrier path；导入/导出/创建/复制/删除/重定向及完整目标外保护；独立图库 named 位按原 STORE 展开 |
| 引用与工程服务 | 全量真实消费者及 module/page/strategy 保存参与者；原厂引用编译同步、分阶段保存、Root85检查、专用正常Close/Open |

`device-catalog`、`data-catalog`、`recipe-catalog`、`picture-catalog`、`language-catalog`、`reference-graph` 等通过 inspection selectors 取得当前内容；驱动 property catalog 的原厂 Get 则是私有clone动作，不能把它混作完全无副作用的普通读取。未知派生控件/驱动、未闭合属性或产品不支持的动作精确拒绝；没有 PLC 运行或下载命令。

## 连接与验证

以本机授权环境的实际版本为准。请检查本次连接记录、工程路径和组件指纹，再按[原生工程入口](pro-native-engineering.md)确认操作范围。原厂软件、连接文件、缓存、工作目录及完整运行资料均保存在本地，不能上传。

更新组件后重新核对运行目录与源码清单。连接不匹配时，停止操作并查明原因。

## 编辑、保存与验收

`stage/run`在同一打开工程中实施program，`execute`可直接提交动作规格。默认direct在一个原生调用内逐动作取当前目标并执行，不使用磁盘permit文件或逐次审批。旧inspect/prepare/permit流程保留为兼容选项，正常操作无需先走它。

`commit`表示是否随编辑保存，不是授权许可。明确的page/module/root-flush动作本身即表示保存要求，无需再加一层commit许可。普通编辑可集中到末尾保存。原厂worker自身仍可能落盘，结果应如实记录。

最终保存前先用真实 pure-sync/close 入口同步关闭策略工作文档。历史策略 Doc83 内部会调用全工程保存，不能贴 child-only 标签使用。各被修改页面/主控/模块在direct中保存，最后单独RootSave；不要跨动作自动接纳未知 storage SHA。错误/timeout 保留 claim 和现场，依据新只读事实仅生成剩余步骤。

界面任务集中一次保存/检查/统一回读。direct将当前读取和执行放在同一队列调用内，减少跨调用的保存/编译状态变化。发生部分执行时，读取实际结果，只继续未完成动作，不重放已成功创建的对象。实际字节与编译缓存、图库hash及空密码尾字节的有限原厂投影按[在线界面施工](pro-native-ui-workflow.md)逐项证据处理，不宽免字段。

配方具名 System key 含 `MCGS_RECIPE_` 前缀，原 strName 容量为32个 UTF-16 code units；所有配方名在创建、复制、改名及 module4 保存前校验，不能仅凭原服务 AL1/dirty0 认定落盘。保存后原 ReadNamedData 完整解析索引及每个具名 CRecipe，比较所有已知列/矩阵/尾耗尽。`recipe-named-persistence-audit` 可核已保存内容而不重放 Save。raw_byte38 未入原 wire，仍按 live STORE 投影保护。具名回读前后如果整文件 SHA 变化，单独记录两个哈希；原72B0B0无Update/AddNew且时序不等于因果，以完整12表字段/BLOB确认仅已授权预期变更，不伪称物理恒定，也不接纳任意业务差异。

独立图库 CPicture 的原厂 STORE 会把内部 named Bitmap 展开成独立内嵌像素；重开后不存在永久嵌套名称链接。`picture-contained-reference-redirect` 支持显式 carrier path 的 private raster 替换，完整保护 path、owner、原 image/像素及其它资源，调用原 init/name setter/Refresh/Dirty/Save，不按重复 hash 猜 owner。最终比较必须核目标像素和其它 draw tree，而不能把 links1→0 当成永久引用成功。

Root85 检查和原 Close/Open 保留原厂自身 UI/警告/持久化语义，不是纯 headless API。原厂可能出现 Recovery 询问，消息循环中的计时保存也可能打开 SaveAs；按本轮已有授权处理真实提示。可用 `native-hwnd` 对确切 PID 的已识别原厂对话框按文字定位按钮应答；未知提示或需要新决定的内容交接用户。不要盲选按钮或把提示隐藏后宣称检查通过。既有关闭重开验收中实际取消SaveAs并选择不恢复后正常完成，原始claim未重发。Root85成功必须核 `native_check_passed`、本次worker entered/returned、返回整型0及检查后compile1；单独 `ok=true` 只表示正常返回。未知错误/警告计数写 unknown，不能编造0或仅用历史 compile1。生命周期默认直接执行；关闭后旧root/指针作废；原生新上下文及完整重开比较单独取证。运行期 PLC/脚本/设备通信不由组态操作执行。

CAniInput 的兼容字段 `words_uint32['54']` 只组合真实 byte54/55 两个0/1布尔值；可写packed值仅0、1、0x100、0x101。+56/+57是对齐填充，私有修改也不写这两字节。该类+60/+74为原编译器根据+58/+5C表达式生成的CByteArray，原工程STORE/LOAD不保存它们，重开构造后可为空；原运行输出在对应布尔为真时可能使用缓存，不能泛称无运行作用。当前业务比较仍精确保护两个真实布尔、源表达式、浮点备用值及所有其它已知字段，原始缓存差异另记，不宽免字节数组或序列化字段。

产品不支持旧 Counter/Timer/Data/Window/Device 动作节点时，`assets/pro-native-bridge/script-adapters` 提供纯文件 `emit(action)` 源码生成器及逐字段合同。返回 source、required_bindings、required_timer_ids、source_evidence、semantic_limits；实际对象/变量、独占状态变量及计时器预约必须由当前 inventory 证明。Window/Device 是原生对象表达式，不能以会话临时serial当永久ID。Counter边沿算法不能借用无关业务变量充当状态；纯Beep不等同WAV播放。该步骤只生成合法Prog文本，提交时仍使用真实source-batch前像与产品能力守卫；不运行生成的源码。
