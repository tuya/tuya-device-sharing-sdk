import json

from .. import strategy
from .default import convert_value as convert_default_value


@strategy.register("enum")
def convert(dp_item: tuple, config_item: dict = None) -> tuple:
    """枚举策略转换规则

    根据 dp value 的值作为 key 从 enumMappingMap 中获取对应的 value 映射的标准指令值
    如果没有找到对应的 value 映射，则使用默认的转换规则
    :param dp_item: dp 值
    :param config_item: 转换规则
    :return: 标准指令值
    """
    dp_key, dp_value = dp_item
    status_key, _ = json.loads(config_item["statusFormat"]).popitem()
    enum_mappings = config_item["enumMappingMap"]
    status_value = None

    key_raw = str(dp_value)
    key_lc = key_raw.lower()

    if key_raw in enum_mappings and "value" in enum_mappings[key_raw]:
        status_value = enum_mappings[key_raw]["value"]
    elif key_lc in enum_mappings and "value" in enum_mappings[key_lc]:
        status_value = enum_mappings[key_lc]["value"]

    # A raw string value that is itself a valid member of valueDesc.range (e.g.
    # "last", which some products do not map in enumMappingMap) is kept as-is
    # instead of being replaced by the first range entry.
    if status_value is None:
        status_value = _value_in_range(config_item, dp_value)

    if status_value is None:
        status_value = convert_default_value(config_item)

    return status_key, status_value


def _value_in_range(config_item: dict, dp_value):
    if not isinstance(dp_value, str):
        return None
    try:
        valid_range = json.loads(config_item.get("valueDesc") or "{}").get("range")
    except (json.JSONDecodeError, TypeError, AttributeError):
        return None
    # A string valueDesc.range would match by substring, so require a list.
    if not isinstance(valid_range, list):
        return None
    return dp_value if dp_value in valid_range else None
