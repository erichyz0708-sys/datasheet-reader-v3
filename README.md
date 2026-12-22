# Datasheet Reader V3.1

面向硬件设计的中文数据手册阅读 Skill。入口是 [SKILL.md](SKILL.md)，包含 Buck、LDO、MOSFET、运放、MCU 和数字外设六类审查清单。

## 使用

将仓库作为名为 `datasheet-reader-v3` 的 Skill 目录加载。附上手册或原理图，说明你要核对的电路和工况即可。例如：

> 帮我审查这张降压电路的使能支路。输入为 24～28 V，检查启动门限和 EN 耐压，写出依据页码及最坏情况计算。

核心脚本也可独立使用。建议 Python 3.11 或更新版本，在仓库根目录运行：

```powershell
python -m pip install -r requirements.txt
python scripts/pdf_inspect.py scan "datasheet.pdf"
python scripts/pdf_inspect.py find "datasheet.pdf" -i -p "Absolute Maximum" -p "Enable"
python scripts/pdf_inspect.py render "datasheet.pdf" --spec "2;3:0,0,1,0.6@300" --out-dir work
python scripts/hw_calc.py --help
```

## 计算回归示例

```powershell
python scripts/hw_calc.py en-divider --vin-min 4 --vin-max 4 --r-top 100000 --tol-pct 10 --i-en-ua 10 --v-en-abs-max 5
python scripts/hw_calc.py ldo-headroom --vin-min 3.3 --vout-max 3.1 --vdo-max 0.2
```

- EN 示例中，正电流表示芯片向节点注入电流。只有上拉电阻时，VEN = VIN + IEN × R，计算范围为 4.9～5.1 V，超过给定上限 0.1 V。脚本按固定偏置电流计算，若偏置有范围，分别代入两端值。该模型不包含钳位。
- LDO 示例中，可用压差和要求均为 0.2 V，符合大于等于的判据，裕量为 0 V。

## 测试

```powershell
python -B -m unittest discover -s tests/regression -v
```

核心测试使用临时合成 PDF。对照 V1.4 文件和真实手册属于可选的本地测试，路径见 [测试文件](tests/regression/test_v3.py) 中的 `V1_SCRIPTS` 和 `CORPUS`。单独克隆本仓库不会取得这些外部样本，缺失时相关检查会跳过或只跑合成数据。

原始 PDF、原理图、裁剪图片、个人项目资料和运行记录请保存在仓库外或 `work/` 中。

## V3.1 使用说明

```powershell
python scripts/hw_calc.py en-divider --vin-min 4V --vin-max 4V --r-top 100kΩ --tol-pct 10 --i-en-ua 10µA --v-en-abs-max 5V
python scripts/hw_calc.py buck-inductor --vin 24V --vout 5V --fsw-khz 500kHz --iout 2A --l-uh 4.7uH
```

- 纯数字沿用原参数单位。完整单位按量纲换算。`--i-en-ua 10mA` 表示 10000 µA，`parsed_inputs.i_en_A` 回显 0.01。回显中电阻用 ohm、电流用 A、频率用 Hz、电感用 H、电容用 F、时间用 s，温度用 °C，百分数保留原值。
- `u`、`µ`、`μ` 等价，`Ω`、`Ω`、`ohm` 等价。区分 m 和 M，千用小写 k。电阻可写 `100k`，带缩放的选项如 `--i-en-ua` 和 `--fsw-khz` 必须写完整单位或使用原来的纯数字，不能写 `10m`、`500k`。
- `scan` 返回封装和订购页候选。大图、矢量密集或含 Symbol 字体的页面会列入 `render_pages`，请按问题选页核对。批量输出使用每条记录的 `spec_index` 和 `path`。同一批次内同页、不同 DPI 或不同裁图不会覆盖；不同批次建议分目录。
- `extract --tables` 在表格前附邻近条件，JSON 见 `table_contexts`，Markdown 见表标题下。续表和字体异常需复看原图。加 `--legacy-tables` 可使用原输出。
- `structure_check.py` 统一 01/1 和 a01/A1。仅非数字焊盘标号 EP、EPAD、DAP、TAB、PAD、THERMAL_PAD 不计入标称脚数。球阵列只核对唯一位置的数量，具体球位需对照封装图。寄存器按双方已知位比较复位值，`reset_compared_mask` 给出实际核对范围，0 表示没有可比位。支持十六进制和二进制 X 未知位。
- GitHub Actions 在 Windows 和 Ubuntu 下运行 Python 3.11、3.12、3.14。仓库外的本地对照材料缺失时，测试报告会显式列出跳过项。
