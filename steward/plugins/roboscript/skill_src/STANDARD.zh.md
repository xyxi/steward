# 通用技能标准

通用技能在声明的约束下，对调用方选定的实体执行某项能力。技能测量当前状态，在所请求的操作已明确时执行，并根据证据报告结果。[CONTRACT.md](CONTRACT.md) 定义参数和结果类型。

下文的 Python 示例使用示意性的辅助函数名称。检查器规则识别源码中的特定模式。凡是需要追踪数据流和控制流才能确定的行为，还要通过审查核实。

## 1. 目标由调用方指定

使用调用方提供的选择器。选择器可以指定 ID，也可以指定类别、支撑关系、邻域和排除项等属性。技能实现中不得出现物体、零件、夹具或任务的名称，不得出现颜色词，也不得内置候选名称、类别或颜色列表。这样，同一能力就能用于其他作业，无需改变目标选择逻辑。

禁止

```python
matches = perceive(categories=("mug", "bowl"), colour="green")
```

允许

```python
matches = perceive(selector=params["target"])
```

检查器规则 `G1`、`G2` 和 `G3` 检测词表中的词和内置集合。技能的 `ego` 值上的方法、用作下标或 `get` 键的返回字段，以及作为 `ego.run`、`ego.call` 或 `ego.job` 第一个参数传入的已注册原语，都是机器人接口名称：它们记入接口列，不计入发现。`G1c` 和 `G2c` 单独报告注释和文档字符串中的词。

## 2. 几何信息须测量或声明

通过感知获取当前尺寸、位置、姿态和接口位置。需要标称几何信息时，使用随作业提供且适用的声明文档。技能实现中不得写入特定场景的尺寸，这样布局或版本改变时，只需更换输入。

禁止

```python
centres = {"socket_a": (0.137, 0.284), "socket_b": (0.219, 0.284)}
```

允许

```python
centres = measured_centres(target) or declared_centres(document, target)
```

检查器规则 `G4` 检测与声明值匹配的数字字面量，以及从名称到坐标的字面量映射。审查时核实几何数据对应的实体和坐标系是否正确。

## 3. 预设通过参数提供

将默认支撑面、备用位置、暂放点、观察视角和重试次数设为参数。默认值必须与场景无关。重试次数可以有固定默认值，支撑面的名称取决于作业。这样，调用方就能设定限额并选择允许使用的备用方案。

禁止

```python
staging = params.get("staging", "counter")
```

允许

```python
staging = params.get("staging")
retries = params.get("retries", 2)
```

检查器规则 `G3` 检测以名称指定的默认值和备用值。审查时核实各项预设均可配置，且其默认值与场景无关。

## 4. 返回存在歧义的候选项

如果多个实体符合条件，或识别结果仍不确定，返回候选项及其测得的属性。只有调用方提供明确的排序规则，且该规则可以确定选择时，才可从多个匹配项中选出一个。排序可以对符合条件的候选项确定先后，但不能将不确定的识别结果变成已验证的匹配。这样，调用方可以进一步限定选择条件，避免对错误的实体执行操作。

禁止

```python
return act(matches[0])
```

允许

```python
choice = resolve_match(matches, ordering=params.get("ordering"))
if choice is None:
    return ambiguous(measured_attributes(matches))
return act(choice)
```

没有检查器规则验证此行为。审查选择路径，并验证多个匹配项、识别不确定以及调用方指定排序规则的情况。

## 5. 结果附带证据

使用 [CONTRACT.md](CONTRACT.md) 定义的结果结构。每项事实陈述都要标明其依据。当前测量标为 `observed`，依据测量得出的结论标为 `inferred`，已发出的动作指令或其回执标为 `commanded`。此前的验证仍要关联到当时的观测。这样，调用方就能区分动作请求和证明动作达成所需结果的证据。

禁止

```python
receipt = move(target, destination)
return {"done": bool(receipt)}
```

允许

```python
receipt = move(target, destination)
measurement = observe_support(target)
return placement_result(receipt=commanded(receipt), support=observed(measurement))
```

没有检查器规则验证结果结构或陈述所依据的证据。审查返回结果，并验证指令执行成功但结果未获确认的情况。

## 6. 技能卡描述能力

用能力命名技能，说明技能做什么以及各参数的含义。名称、描述和参数文档中不得出现任务名称、阶段、场景或特定物体。为参数定义类型并编写文档。这样，调用方就能选择操作，并提供当前作业所需的输入。

禁止

```python
NAME = "complete_shuttle_cycle"
DESCRIPTION = "STAGE RECIPE. Call it with {}."
```

允许

```python
NAME = "transfer"
DESCRIPTION = "Move a selected entity to a supplied destination."
PARAMS = {"target": "Entity to move", "destination": "Placement pose"}

def transfer(target: Selector, destination: Pose) -> Result:
    return move_selected(target, destination)
```

检查器规则 `G6` 在技能卡文本中检测任务和阶段词汇以及表示阶段流程的措辞。`G1` 和 `G2` 也适用于技能卡中的字符串。审查时核实参数类型和文档，并检查词表之外的场景名称。

## 7. 机器人参数来自机器人描述

从机器人描述中读取实际的连杆和关节名称、可达范围和夹爪宽度。技能从各自的描述中获取这些信息后，不同配置的机器人便可使用同一技能。

禁止

```python
inspect(joint="wrist_pitch", reach_m=0.427)
```

允许

```python
inspect(joint=robot.active_joint, reach_m=robot.reach_m)
```

检查器规则 `G5` 检测已知的机器人、连杆、关节和夹爪名称。同样的机器人接口名称记入接口列，不计入发现。审查时核实机器人几何信息和限值的来源。

## 8. 恢复操作依据测量状态

根据测得的条件触发恢复，例如所持实体不符，或姿态误差超过给定容差。根据当前状态和调用方的约束选择恢复动作。这样，只要出现相应的故障，就可以采用相同的恢复操作。

禁止

```python
if target["category"] == "mug":
    regrasp(target)
```

允许

```python
if measured_pose_error(target) > params["pose_tolerance"]:
    regrasp(target)
```

检查器规则 `G2` 检测条件中的已知名称。`G7` 检测简单的禁用分支和恒假的判断条件。审查时核实恢复操作是否依据测量状态。

## 场景知识应存放的位置

- **作业指令。** 作业指定移动什么以及移到哪里。例如，调用方可以要求将绿碗移到餐边柜上，并为碗和餐边柜分别提供选择器。
- **感知。** 通过观测获取场景状态。例如，重新观测开口可以测量其位置和姿态，并报告测量的不确定性。
- **声明文档。** 作业可通过夹具图纸、装配手册或机器人描述，提供适用的标称信息。例如，夹具图纸在夹具的局部坐标系中给出开口中心，感知则确定夹具的当前姿态。

## 行内豁免

将 `# generality: allow G4 - <reason>` 放在被标记的行上或紧邻的上一行。指定确切的规则，并说明在该处接受此项发现的理由。豁免在相应行抑制该规则，报告会列出每项已豁免的发现及其理由。`G1` 不可豁免。

在插件根目录运行 `python scripts/check_generality.py --check`。检查按技能执行各自的上限。标为 `standard` 的技能，或在名称以 `_next` 结尾的根目录下扫描的技能，不得有任何未豁免的发现。
