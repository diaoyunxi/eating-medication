# -*- coding: utf-8 -*-
import json
import os
import threading
from datetime import datetime
from utils.logger import setup_logger

# 中文数字映射，用于解析中文剂量（如"两片"、"半片"）
CN_NUM = {'零': 0, '半': 0.5, '一': 1, '两': 2, '二': 2, '三': 3, '四': 4,
          '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}


def _parse_dosage(s):
    """解析剂量字符串，支持阿拉伯数字、小数与中文数字

    Returns:
        float 或 None: 解析成功返回剂量数值，无法识别时返回 None
                       (调用方应对 None 做告警处理，避免老人漏服药而系统静默忽略)
    """
    import re
    text = str(s).strip()
    if not text:
        return None
    # 先尝试匹配小数（如 "1.5", "0.5"）
    match = re.search(r'\d+\.?\d*', text)
    if match:
        return float(match.group())
    # 尝试中文数字
    for k, v in CN_NUM.items():
        if k in text:
            return v
    # 无法识别：返回 None 而非 0，防止静默忽略服药记录 (CWE-755)
    return None


class MedicationManager:
    def __init__(self, data_path="data/medications.json"):
        self.data_path = data_path
        self.logger = setup_logger()
        self._lock = threading.Lock()
        self.medications = self.load()

    def load(self):
        """加载药品数据，若文件不存在或损坏则返回空列表并修复文件"""
        with self._lock:
            try:
                if os.path.exists(self.data_path):
                    with open(self.data_path, 'r', encoding='utf-8') as f:
                        content = f.read().strip()
                        if content:
                            data = json.loads(content)
                            if isinstance(data, list):
                                return data
                            else:
                                # 数据格式异常时先备份原文件，避免直接覆盖丢失数据
                                self.logger.error(f"药品数据格式错误，期望列表但得到 {type(data)}，备份原文件")
                                import shutil
                                shutil.copy2(self.data_path, self.data_path + '.bak')
            except json.JSONDecodeError as e:
                self.logger.error(f"药品数据 JSON 解析失败: {e}")
                # JSON 解析失败也备份原文件
                if os.path.exists(self.data_path):
                    import shutil
                    shutil.copy2(self.data_path, self.data_path + '.bak')
            except Exception as e:
                self.logger.error(f"加载药品数据失败: {e}")

            os.makedirs(os.path.dirname(self.data_path) or ".", exist_ok=True)
            try:
                with open(self.data_path, 'w', encoding='utf-8') as f:
                    json.dump([], f, indent=2, ensure_ascii=False)
            except Exception as e:
                self.logger.error(f"创建默认药品文件失败: {e}")
            return []

    def save(self):
        """保存药品数据到文件（P11：临时文件 + os.replace 原子写入，加锁保护）"""
        with self._lock:
            try:
                os.makedirs(os.path.dirname(self.data_path) or ".", exist_ok=True)
                tmp = self.data_path + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(self.medications, f, indent=2, ensure_ascii=False)
                os.replace(tmp, self.data_path)
            except Exception as e:
                self.logger.error(f"保存药品数据失败: {e}")

    def add_medication(self, name, total_quantity, dosage_per_use, reminder_days=5):
        """添加药品（线程安全）"""
        with self._lock:
            for med in self.medications:
                if med.get('name') == name:
                    self.logger.warning(f"药品 {name} 已存在，将更新")
                    # 重新登记总量通常意味着补货（或修正登记错误）：按总量变化
                    # 同步调整剩余量，既不抹掉已消耗记录，也不让 remaining 与 total
                    # 长期不一致（例如补到 20 片却仍显示只剩 8 片、反复触发低库存）。
                    old_total = med.get('total', 0)
                    remaining = med.get('remaining', old_total)
                    delta = total_quantity - old_total
                    med['remaining'] = max(0, min(total_quantity, remaining + delta))
                    med['total'] = total_quantity
                    med['dosage_per_use'] = dosage_per_use
                    med['reminder_days'] = reminder_days
                    med['last_updated'] = datetime.now().isoformat()
                    self._save_unlocked()
                    return

            self.medications.append({
                "name": name,
                "total": total_quantity,
                "dosage_per_use": dosage_per_use,
                "remaining": total_quantity,
                "reminder_days": reminder_days,
                "last_updated": datetime.now().isoformat()
            })
            self._save_unlocked()

    def _save_unlocked(self):
        """内部保存方法（调用时已持有锁，避免死锁）"""
        try:
            os.makedirs(os.path.dirname(self.data_path) or ".", exist_ok=True)
            tmp = self.data_path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.medications, f, indent=2, ensure_ascii=False)
            os.replace(tmp, self.data_path)
        except Exception as e:
            self.logger.error(f"保存药品数据失败: {e}")

    def consume(self, med_name, dosage_str):
        """消耗药品（从提醒确认调用，线程安全）"""
        with self._lock:
            try:
                # 使用 _parse_dosage 支持中文数字（如"两片"、"半片"）
                parsed = _parse_dosage(dosage_str)
                if parsed is None:
                    # 安全修复 (CWE-755): 无法解析剂量时记录告警而非静默忽略
                    # 避免老人实际服药但系统因解析失败而未记录
                    self.logger.warning(
                        f"药品消耗失败: 无法解析剂量 '{dosage_str}' (药品: {med_name})，"
                        "请检查剂量格式是否正确"
                    )
                    return False
                dose = float(parsed)
                if dose <= 0:
                    self.logger.warning(
                        f"药品消耗失败: 解析后剂量为 {dose} (药品: {med_name})，"
                        "剂量必须为正数"
                    )
                    return False

                for med in self.medications:
                    if med.get('name') == med_name:
                        med['remaining'] = max(0, med.get('remaining', 0) - dose)
                        med['last_updated'] = datetime.now().isoformat()
                        self.logger.info(f"药品消耗: {med_name} -{dose}, 剩余 {med['remaining']}")
                        self.check_low(med)
                        self._save_unlocked()
                        return True
                self.logger.warning(f"未找到药品: {med_name}")
                return False
            except Exception as e:
                self.logger.error(f"消耗药品失败: {e}")
                return False

    def check_low(self, med):
        """检查药品是否低于提醒阈值，返回 (药品名, 剩余天数) 或 (None, None)

        剩余天数 = 剩余量 / (每次用量 × 每日次数)
        若 medication 数据中无 daily_frequency 字段，默认按每日 1 次计算。
        """
        try:
            dosage = med.get('dosage_per_use', 0)
            if dosage <= 0:
                return None, None
            remaining = med.get('remaining', 0)
            # 每日总消耗 = 每次用量 × 每日服用次数（默认 1 次/天）
            daily_frequency = med.get('daily_frequency', 1)
            if daily_frequency <= 0:
                daily_frequency = 1
            daily_consumption = dosage * daily_frequency
            days_left = remaining / daily_consumption
            threshold = med.get('reminder_days', 5)
            if days_left < threshold:
                return med.get('name'), days_left
        except Exception as e:
            self.logger.error(f"低库存检查出错: {e}")
        return None, None

    def get_all(self):
        with self._lock:
            return self.medications if self.medications else []
