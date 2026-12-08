# This Python file uses the following encoding: utf-8
# @author runhey
# github https://github.com/runhey
from tasks.GuguArtStudio.config import GuguArtStudio
from tasks.GuildActivityMonitor.config import GuildActivityMonitor
from tasks.OtherWorldTwilight.config import OtherWorldTwilight
from typing import Dict, Any

import re
import inflection

from pathlib import Path
from pydantic import BaseModel, ValidationError, Field, model_validator

from module.config.utils import *
from module.logger import logger

# 导入配置的Python文件
from tasks.Component.config_base import ConfigBase, TimeDelta
from tasks.Exploration.config import Exploration
from tasks.RyouToppa.config import RyouToppa
from tasks.Dokan.config import Dokan
from tasks.Script.config import Script
from tasks.Restart.config import Restart
from tasks.GlobalGame.config import GlobalGame
# 每日任务-----------------------------------------------------------------------------------------------------
from tasks.AreaBoss.config import AreaBoss
from tasks.ExperienceYoukai.config import ExperienceYoukai
from tasks.GoldYoukai.config import GoldYoukai
from tasks.Nian.config import Nian
from tasks.KekkaiUtilize.config import KekkaiUtilize
from tasks.KekkaiActivation.config import KekkaiActivation
from tasks.DemonEncounter.config import DemonEncounter
from tasks.DailyTrifles.config import DailyTrifles
from tasks.DailyTriflesSpecial.config import DailyTriflesSpecial
from tasks.SameHeartTeam.config import SameHeartTeam
from tasks.SameHeartTeamOrochi.config import SameHeartTeamOrochi
from tasks.SameHeartTeamAwaken.config import SameHeartTeamAwaken
from tasks.TalismanPass.config import TalismanPass
from tasks.Pets.config import Pets
from tasks.SoulsTidy.config import SoulsTidy
from tasks.Delegation.config import Delegation
from tasks.WantedQuests.config import WantedQuests
from tasks.Tako.config import Tako
from tasks.AutoCheckinBigGod.config import AutoCheckinBigGod
# ----------------------------------------------------------------------------------------------------------------------
from tasks.Orochi.config import Orochi
from tasks.OrochiMoans.config import OrochiMoans
from tasks.Sougenbi.config import Sougenbi
from tasks.FallenSun.config import FallenSun
from tasks.EternitySea.config import EternitySea
from tasks.SixRealms.config import SixRealms
from tasks.RealmRaid.config import RealmRaid
from tasks.CollectiveMissions.config import CollectiveMissions
from tasks.Hunt.config import Hunt
from tasks.AbyssShadows.config import AbyssShadows
from tasks.GuildBanquet.config import GuildBanquet
from tasks.DemonRetreat.config import DemonRetreat
from tasks.GuildActivityMonitor.config import GuildActivityMonitor

# 这一部分是活动的配置-----------------------------------------------------------------------------------------------------
from tasks.ActivityShikigami.config import ActivityShikigami
from tasks.MartialTournament.config import MartialTournament
from tasks.MetaDemon.config import MetaDemon
from tasks.FrogBoss.config import FrogBoss
from tasks.FloatParade.config import FloatParade
from tasks.LBS.config import LBS
from tasks.Quiz.config import Quiz
from tasks.KittyShop.config import KittyShop
from tasks.DyeTrials.config import DyeTrials
# ----------------------------------------------------------------------------------------------------------------------

# 肝帝专属---------------------------------------------------------------------------------------------------------------
from tasks.BondlingFairyland.config import BondlingFairyland
from tasks.EvoZone.config import EvoZone
from tasks.GoryouRealm.config import GoryouRealm
from tasks.Hyakkiyakou.config import Hyakkiyakou
from tasks.HeroTest.config import HeroTest
from tasks.FindJade.config import FindJade
from tasks.MemoryScrolls.config import MemoryScrolls
# ----------------------------------------------------------------------------------------------------------------------

# 每周任务---------------------------------------------------------------------------------------------------------------
from tasks.TrueOrochi.config import TrueOrochi
from tasks.RichMan.config import RichMan
from tasks.Secret.config import Secret
from tasks.WeeklyTrifles.config import WeeklyTrifles
from tasks.MysteryShop.config import MysteryShop
from tasks.Duel.config import Duel
from tasks.Chess.config import Chess
# ----------------------------------------------------------------------------------------------------------------------

# 多账号专属---------------------------------------------------------------------------------------------------------------
from tasks.Component.MultiAccount.account_library import MultiAccountAccounts
from tasks.MultiAccountKekkaiUtilize.config import MultiAccountKekkaiUtilize
from tasks.MultiAccountKekkaiUtilizeNew.config import MultiAccountKekkaiUtilizeNew
from tasks.MultiAccountKekkaiActivationNew.config import MultiAccountKekkaiActivationNew
from tasks.MultiAccountKekkaiActivation.config import MultiAccountKekkaiActivation
from tasks.MultiAccountDelegation.config import MultiAccountDelegation
from tasks.MultiAccountAreaBoss.config import MultiAccountAreaBoss
from tasks.MultiAccountHunt.config import MultiAccountHunt
from tasks.MultiAccountRepeat.config import MultiAccountRepeat
from tasks.MultiAccountTaskOrchestration.config import MultiAccountTaskOrchestration
from tasks.MultiAccountRepeatNewNormal.config import MultiAccountRepeatNewNormal
from tasks.MultiAccountRepeatNewCollection.config import MultiAccountRepeatNewCollection
from tasks.MultiAccountCooperation.config import MultiAccountCooperation
from tasks.MultiAccountRepeatNewFixed.config import MultiAccountRepeatNewFixed
from tasks.MultiAccountRepeatTimed.config import MultiAccountRepeatTimed
from tasks.Component.MultiAccount.shared_public_accounts import SharedPublicAccounts
from tasks.MultiAccountRepeatMorning.config import MultiAccountRepeatMorning
from tasks.MultiAccountRepeatAfternoon.config import MultiAccountRepeatAfternoon
from tasks.MultiAccountRepeatMidnight.config import MultiAccountRepeatMidnight
from tasks.MultiAccountRepeatDay.config import MultiAccountRepeatDay
from tasks.MultiAccountRepeatWeek.config import MultiAccountRepeatWeek
from tasks.MultiAccountRepeatMonth.config import MultiAccountRepeatMonth
# ----------------------------------------------------------------------------------------------------------------------

class ConfigModel(ConfigBase):
    config_name: str = "oas"
    running_task: str = ''
    script: Script = Field(default_factory=Script)
    restart: Restart = Field(default_factory=Restart)
    global_game: GlobalGame = Field(default_factory=GlobalGame)

    # 这些是每日任务的
    area_boss: AreaBoss = Field(default_factory=AreaBoss)
    experience_youkai: ExperienceYoukai = Field(default_factory=ExperienceYoukai)
    gold_youkai: GoldYoukai = Field(default_factory=GoldYoukai)
    nian: Nian = Field(default_factory=Nian)
    realm_raid: RealmRaid = Field(default_factory=RealmRaid)
    ryou_toppa: RyouToppa = Field(default_factory=RyouToppa)
    kekkai_utilize: KekkaiUtilize = Field(default_factory=KekkaiUtilize)
    kekkai_activation: KekkaiActivation = Field(default_factory=KekkaiActivation)
    demon_encounter: DemonEncounter = Field(default_factory=DemonEncounter)
    daily_trifles: DailyTrifles = Field(default_factory=DailyTrifles)
    daily_trifles_special: DailyTriflesSpecial = Field(default_factory=DailyTriflesSpecial)
    same_heart_team: SameHeartTeam = Field(default_factory=SameHeartTeam)
    same_heart_team_orochi: SameHeartTeamOrochi = Field(default_factory=SameHeartTeamOrochi)
    same_heart_team_awaken: SameHeartTeamAwaken = Field(default_factory=SameHeartTeamAwaken)
    talisman_pass: TalismanPass = Field(default_factory=TalismanPass)
    pets: Pets = Field(default_factory=Pets)
    souls_tidy: SoulsTidy = Field(default_factory=SoulsTidy)
    delegation: Delegation = Field(default_factory=Delegation)
    exploration: Exploration = Field(default_factory=Exploration)
    wanted_quests: WantedQuests = Field(default_factory=WantedQuests)
    tako: Tako = Field(default_factory=Tako)
    auto_checkin_big_god: AutoCheckinBigGod = Field(default_factory=AutoCheckinBigGod)

    # 这些是刷御魂的
    orochi: Orochi = Field(default_factory=Orochi)
    orochi_moans: OrochiMoans = Field(default_factory=OrochiMoans)
    sougenbi: Sougenbi = Field(default_factory=Sougenbi)
    fallen_sun: FallenSun = Field(default_factory=FallenSun)
    eternity_sea: EternitySea = Field(default_factory=EternitySea)
    six_realms: SixRealms = Field(default_factory=SixRealms)
    other_world_twilight : OtherWorldTwilight = Field(default_factory=OtherWorldTwilight)

    # 这些是活动的
    activity_shikigami: ActivityShikigami = Field(default_factory=ActivityShikigami)
    martial_tournament: MartialTournament = Field(default_factory=MartialTournament)
    meta_demon: MetaDemon = Field(default_factory=MetaDemon)
    frog_boss: FrogBoss = Field(default_factory=FrogBoss)
    float_parade: FloatParade = Field(default_factory=FloatParade)
    lbs: LBS = Field(default_factory=LBS)
    quiz: Quiz = Field(default_factory=Quiz)
    kitty_shop: KittyShop = Field(default_factory=KittyShop)
    dye_trials: DyeTrials = Field(default_factory=DyeTrials)
    gugu_art_studio: GuguArtStudio = Field(default_factory=GuguArtStudio)

    # 这些是肝帝专属
    bondling_fairyland: BondlingFairyland = Field(default_factory=BondlingFairyland)
    evo_zone: EvoZone = Field(default_factory=EvoZone)
    goryou_realm: GoryouRealm = Field(default_factory=GoryouRealm)
    hyakkiyakou: Hyakkiyakou = Field(default_factory=Hyakkiyakou)
    hero_test: HeroTest = Field(default_factory=HeroTest)
    find_jade: FindJade = Field(default_factory=FindJade)
    memory_scrolls: MemoryScrolls = Field(default_factory=MemoryScrolls)

    # 这些是每周任务
    true_orochi: TrueOrochi = Field(default_factory=TrueOrochi)
    rich_man: RichMan = Field(default_factory=RichMan)
    secret: Secret = Field(default_factory=Secret)
    weekly_trifles: WeeklyTrifles = Field(default_factory=WeeklyTrifles)
    mystery_shop: MysteryShop = Field(default_factory=MysteryShop)
    duel: Duel = Field(default_factory=Duel)
    chess: Chess = Field(default_factory=Chess)

    # 多账号专属
    multi_account_accounts: MultiAccountAccounts = Field(default_factory=MultiAccountAccounts)
    multi_account_kekkai_utilize: MultiAccountKekkaiUtilize = Field(default_factory=MultiAccountKekkaiUtilize)
    multi_account_kekkai_utilize_new: MultiAccountKekkaiUtilizeNew = Field(default_factory=MultiAccountKekkaiUtilizeNew)
    multi_account_kekkai_activation_new: MultiAccountKekkaiActivationNew = Field(default_factory=MultiAccountKekkaiActivationNew)
    multi_account_kekkai_activation: MultiAccountKekkaiActivation = Field(default_factory=MultiAccountKekkaiActivation)
    multi_account_delegation: MultiAccountDelegation = Field(default_factory=MultiAccountDelegation)
    multi_account_area_boss: MultiAccountAreaBoss = Field(default_factory=MultiAccountAreaBoss)
    multi_account_hunt: MultiAccountHunt = Field(default_factory=MultiAccountHunt)
    multi_account_repeat: MultiAccountRepeat = Field(default_factory=MultiAccountRepeat)
    multi_account_shared_accounts: SharedPublicAccounts = Field(default_factory=SharedPublicAccounts)
    multi_account_task_orchestration: MultiAccountTaskOrchestration = Field(default_factory=MultiAccountTaskOrchestration)
    multi_account_repeat_new_normal: MultiAccountRepeatNewNormal = Field(default_factory=MultiAccountRepeatNewNormal)
    multi_account_repeat_new_collection: MultiAccountRepeatNewCollection = Field(default_factory=MultiAccountRepeatNewCollection)
    multi_account_cooperation: MultiAccountCooperation = Field(default_factory=MultiAccountCooperation)
    multi_account_repeat_new_fixed: MultiAccountRepeatNewFixed = Field(default_factory=MultiAccountRepeatNewFixed)
    multi_account_repeat_timed: MultiAccountRepeatTimed = Field(default_factory=MultiAccountRepeatTimed)
    multi_account_repeat_morning: MultiAccountRepeatMorning = Field(default_factory=MultiAccountRepeatMorning)
    multi_account_repeat_afternoon: MultiAccountRepeatAfternoon = Field(default_factory=MultiAccountRepeatAfternoon)
    multi_account_repeat_midnight: MultiAccountRepeatMidnight = Field(default_factory=MultiAccountRepeatMidnight)
    multi_account_repeat_day: MultiAccountRepeatDay = Field(default_factory=MultiAccountRepeatDay)
    multi_account_repeat_week: MultiAccountRepeatWeek = Field(default_factory=MultiAccountRepeatWeek)
    multi_account_repeat_month: MultiAccountRepeatMonth = Field(default_factory=MultiAccountRepeatMonth)

    # 阴阳寮
    collective_missions: CollectiveMissions = Field(default_factory=CollectiveMissions)
    hunt: Hunt = Field(default_factory=Hunt)
    dokan: Dokan = Field(default_factory=Dokan)
    abyss_shadows: AbyssShadows = Field(default_factory=AbyssShadows)
    guild_banquet: GuildBanquet = Field(default_factory=GuildBanquet)
    demon_retreat: DemonRetreat = Field(default_factory=DemonRetreat)
    guild_activity_monitor: GuildActivityMonitor = Field(default_factory=GuildActivityMonitor)

    def __init__(self, config_name: str=None, **data) -> None:
        """

        :param config_name:
        """
        if data:
            data.pop("multi_account_repeat_new", None)
            if config_name:
                data["config_name"] = config_name
            super().__init__(**data)
            return
        if not config_name:
            super().__init__()
            return
        data = self.read_json(config_name)
        data.pop("multi_account_repeat_new", None)
        data["config_name"] = config_name
        super().__init__(**data)

    @model_validator(mode="after")
    def sync_public_activation_preference(self):
        self.multi_account_kekkai_activation_new.observe_public_card_type(self.kekkai_activation.activation_config.card_type)
        return self

    def __setattr__(self, key, value):
        """
        只要修改属性就会触发这个函数 自动保存
        :param key:
        :param value:
        :return:
        """
        super().__setattr__(key, value)
        logger.info("auto save config")
        self.save()

    @staticmethod
    def read_json(config_name: str) -> dict:
        """
        读文件 没有额外操作
        :param config_name:  不带后缀
        :return:
        """
        filepath = Path.cwd() / "config" / f"{config_name}.json"
        return read_file(filepath)

    @staticmethod
    def write_json(config_name: str, data) -> None:
        """

        :param config_name: 不带后缀
        :param data:  字典而不是字符串
        :return:
        """
        filepath = Path.cwd() / "config" / f"{config_name}.json"
        write_file(filepath, data)

    def gui_args(self, task: str) -> str:
        """
        返回提供给gui显示的参数
        :param task: 输入的是任务的名称英文 如'Script' 或者是'script'都是可以的
        :return: 返回的是pydantic给我们结构化的输出的信息, 如果不能获取就返回空的str
        """
        task = convert_to_underscore(task)
        task_gui = getattr(self, task, None)
        if task_gui is None:
            logger.warning(f'{task} is no inexistence')
            return ''

        schema2 = task_gui.schema()
        # https://github.com/pydantic/pydantic/discussions/5687
        if 'definitions' in schema2:
            if 'Scheduler' in schema2['definitions']:
                if 'properties' in schema2['definitions']['Scheduler']:
                    properties = schema2['definitions']['Scheduler']['properties']
                    if 'success_interval' in properties:
                        properties['success_interval']['type'] = 'string'
                    if 'failure_interval' in properties:
                        properties['failure_interval']['type'] = 'string'
        return json.dumps(schema2)

    def gui_task(self, task: str) -> str:
        """
        返回提供给gui显示的参数
        :param task:
        :return:
        """
        task_name = convert_to_underscore(task)
        task = getattr(self, task_name, None)
        if task is None:
            logger.warning(f'{task_name} is no inexistence')
            return ''
        return task.json()

    def save(self) -> None:
        """

        :return:
        """
        self.sync_public_activation_preference()  # Also cover in-place edits and task/group copies.
        self.write_json(self.config_name, self.model_dump())

    @staticmethod
    def type(key: str) -> str:
        """
        输入模型的键值，获取这个字段对象的类型 比如输入是orochi输出是Orochi
        :param key:
        :return:
        """
        field_type: str = str(ConfigModel.__annotations__[key])
        # return field_type
        if '.' in field_type:
            classname = field_type.split('.')[-1][:-2]
            return classname
        else:
            classname = re.findall(r"'([^']*)'", field_type)[0]
            return classname

    @staticmethod
    def deep_get(obj, keys: str, default=None):
        """
        递归获取模型的值
        :param obj:
        :param keys:
        :param default:
        :return:
        """
        if not isinstance(keys, list):
            keys = keys.split('.')
        value = obj
        try:
            for key in keys:
                value = getattr(value, key)
        except AttributeError:
            return default
        return value

    @staticmethod
    def deep_set(obj, keys: str, value) -> bool:
        if not isinstance(keys, list):
            keys = keys.split('.')
        current_obj = obj
        try:
            for key in keys[:-1]:
                current_obj = getattr(current_obj, key)
            setattr(current_obj, keys[-1], value)
            return True
        except (AttributeError, KeyError):
            return False

    # ----------------------------------- fastapi -----------------------------------
    def script_task(self, task: str) -> dict:
        """

        :param task: 同gui_args函数
        :return:
        """
        task = convert_to_underscore(task)
        task = getattr(self, task, None)
        if task is None:
            logger.warning(f'{task} is no inexistence')
            return {}

        schema = task.model_json_schema()
        definitions = schema.get("$defs", {})

        def resolve(definition):
            ref = definition.get("$ref")
            return definitions.get(ref.rsplit("/", 1)[-1], {}) if ref else definition

        def merge_value(group, values):
            result = []
            for key, definition in group.get("properties", {}).items():
                if values.get(key) == 0xABCDEF:
                    continue
                resolved = resolve(definition)
                kind = definition.get("type", resolved.get("type"))
                # Nested schedulers, task lists, private configs and forbid periods
                # are edited by their feature-specific pages, not scalar controls.
                if kind == "object" or (kind == "array" and
                        resolve(resolved.get("items", {})).get("type") == "object"):
                    continue
                default = definition.get("default", resolved.get("default"))
                if "default" not in definition and "default" not in resolved:
                    # Required fields cannot invent a default. Current value is
                    # still safe to display; absent fields have no scalar editor.
                    if key not in values:
                        continue
                    default = values[key]
                item = {
                    "name": key,
                    "title": definition.get("title", inflection.underscore(key)),
                    "default": default,
                    "value": values.get(key, default),
                    "type": "enum" if "enum" in resolved else kind or "string",
                }
                if "description" in definition:
                    item["description"] = definition["description"]
                if "enum" in resolved:
                    item["enumEnum"] = resolved["enum"]
                result.append(item)
            return result

        groups = {}
        for key, definition in schema.get("properties", {}).items():
            group = resolve(definition.get("items", definition))
            if "properties" in group:
                groups[key] = group
        result = {}
        for key, value in task.model_dump(context={"hide": True}).items():
            if value == 0xABCDEF or not isinstance(value, dict):
                continue
            group = groups.get(key)
            if group is None:
                # Indexed account serialization uses account_list_1, _2, ...
                group_name = next((name for name in groups
                                   if key.startswith(name + "_") and key[len(name) + 1:].isdigit()), None)
                group = groups.get(group_name)
            if group is not None:
                result[key] = merge_value(group, value)
        return result

    def script_set_arg(self, task: str, group: str, argument: str, value) -> bool:
        # 验证参数
        task = convert_to_underscore(task)
        group = convert_to_underscore(group)
        argument = convert_to_underscore(argument)

        # pandtic验证
        if isinstance(value, str) and len(value) == 8:
            try:
                value = datetime.strptime(value, '%H:%M:%S').time()
            except ValueError:
                pass
        if isinstance(value, str) and len(value) == 11:
            try:
                date_time = datetime.strptime(value, '%d %H:%M:%S')
                value = TimeDelta(days=date_time.day, hours=date_time.hour, minutes=date_time.minute, seconds=date_time.second)
            except ValueError:
                pass
        if isinstance(value, str) and len(value) == 19:
            try:
                value = datetime.strptime(value, '%Y-%m-%d %H:%M:%S')
            except ValueError:
                pass
        if isinstance(value, str) and value == 'true':
            value = True
        if isinstance(value, str) and value == 'false':
            value = False

        task_object = getattr(self, task, None)
        group_object = getattr(task_object, group, None)
        if group_object is None:  # deal list
            matchs = re.findall(r'\d+', group)
            index = int(matchs[-1]) - 1 if matchs else None
            # 序列化器会把内部 account_list 展开成 account_list_1 等表单组。
            # dict(task_object) 得到的是序列化副本，修改它不会回写真实模型；必须
            # 通过真实列表字段定位元素。
            list_name = re.sub(r'_\d+$', '', group)
            model_list = getattr(task_object, list_name, None)
            if isinstance(model_list, list) and index is not None and 0 <= index < len(model_list):
                group_object = model_list[index]
        argument_object = getattr(group_object, argument, None)

        if argument_object is None:
            logger.error(f'Set arg {task}.{group}.{argument}.{value} failed')
            return False

        # XXX temp implementation to enable oasx control the datetime configuration globally rather than a single task
        if task == "restart" and group == "task_config" and argument == "reset_task_datetime_enable" and value == True:
            date_time = self.restart.task_config.reset_task_datetime
            logger.info(f"reset_task_datetime={date_time}")
            self.reset_datetime_for_all_enabled_tasks(date_time)

        # 设置参数
        try:
            setattr(group_object, argument, value)
            if group == "scheduler":
                apply_week_rule_edit(group_object, argument)
            logger.info(f'Set arg {self.config_name}.{task}.{group}.{argument}.{value}')
            self.save()  # 我是没有想到什么方法可以使得属性改变自动保存的
            return True
        except ValidationError as e:
            logger.error(e)
            return False

    def copy_script_task(self, task_name: str, source_task: BaseModel) -> bool:
        model_task_name = convert_to_underscore(task_name)
        try:
            setattr(self, model_task_name, source_task)
            self.save()
            logger.info(f'Copy task {model_task_name} success')
            return True
        except ValidationError as e:
            logger.error(e)
            return False

    def copy_task_group(self, task_name: str, group_name: str, source_task: BaseModel) -> bool:
        model_task_name = convert_to_underscore(task_name)
        model_group_name = convert_to_underscore(group_name)
        task_object = getattr(self, model_task_name, None)
        if not task_object:
            return False
        source_group_obj = getattr(source_task, model_group_name, None)
        if not source_group_obj:
            return False
        try:
            setattr(task_object, model_group_name, source_group_obj)
            self.save()
            logger.info(f'Copy task group {model_task_name}.{model_group_name} success')
            return True
        except ValidationError as e:
            logger.error(e)
            return False

    def replace_next_run(self, d, dt: datetime):
        for k, v in d.items():
            if isinstance(v, dict):
                self.replace_next_run(v, dt=dt)
            elif k == "next_run":
                d[k] = dt
                # convert value to datetime if it's a str
                if isinstance(v, str):
                    current_time = datetime.strptime(v, "%Y-%m-%d %H:%M:%S")
                    if current_time != dt:
                        d[k] = dt.strftime("%Y-%m-%d %H:%M:%S")
                # already a datetime value
                elif isinstance(v, datetime) and v != dt:
                    d[k] = dt.strftime("%Y-%m-%d %H:%M:%S")

    def reset_datetime_for_all_enabled_tasks(self, task_datetime: datetime):
        logger.warn(f"trying to reset datetime of all tasks to: {task_datetime}")
        # logger.info(f"current config: {self.dict()}")
        data = self.dict()
        self.replace_next_run(data, task_datetime)
        # logger.info(f"new config: {data}")

        # write to json config  file
        self.write_json(self.config_name, data)

        # reload from the newly modified json config file
        data = self.read_json(self.config_name)
        super().__init__(**data)


if __name__ == "__main__":
    try:
        c = ConfigModel("oas1")
    except ValidationError as e:
        print(e)
        c = ConfigModel()

    print(c.script_task('GuildBanquet'))
