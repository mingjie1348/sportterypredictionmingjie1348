"""scripts.commands — 自动流水线内部动作白名单、参数校验与命令构建

只允许固定脚本 + 受校验的参数; 所有命令均以参数列表形式交给 Popen,
不经过 shell, 因此不存在命令注入/通配符展开。
"""
import os
import re
import sys
from math import isfinite
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKSPACE = Path(os.environ.get('SPORTTERY_WORKSPACE') or ROOT).resolve()
PRED_DIR = WORKSPACE / 'predictions'

# 输入文本: 数字/字母/中文(周X)/逗号/顿号/短横/空格 (如 261121周六001-020)
INPUT_RE = re.compile(r'^[0-9A-Za-z\u4e00-\u9fa5,，、\-\s]{1,80}$')
PRED_FILE_RE = re.compile(r'^pred_[0-9A-Za-z_\u4e00-\u9fa5]+\.json$')
TEAM_RE = re.compile(r'^[\u4e00-\u9fa5A-Za-z0-9·．.\- ]{1,32}$')
SOURCE_RE = re.compile(r'^[A-Za-z0-9_\-]{1,16}$')


class ValidationError(ValueError):
    """参数不合法 (HTTP 400)"""


def _python(script):
    return [sys.executable, str(ROOT / script)]


def _text(params, name, label, required=True):
    raw = params.get(name)
    if raw is None:
        raw = ''
    if not isinstance(raw, str):
        raise ValidationError(f'{label} 必须是文本')
    value = raw.strip()
    if not value:
        if required:
            raise ValidationError(f'{label} 不能为空')
        return ''
    if not INPUT_RE.match(value):
        raise ValidationError(f'{label} 含非法字符 (只允许数字/周几/逗号/短横/空格)')
    return value


def _choice(params, name, label, options, default):
    value = params.get(name, default)
    if not isinstance(value, str) or value not in options:
        raise ValidationError(f'{label} 只能是: {"/".join(options)}')
    return value


def _flag(params, name):
    value = params.get(name, False)
    if value in (True, 1, '1', 'true', 'on'):
        return True
    if value in (False, 0, None, '', '0', 'false', 'off'):
        return False
    raise ValidationError(f'开关 {name} 取值不合法')


def _pred_path(params):
    name = (params.get('file') or '').strip()
    if not name:
        raise ValidationError('请选择预测文件')
    if not PRED_FILE_RE.match(name):
        raise ValidationError('预测文件名不合法')
    path = (PRED_DIR / name).resolve()
    if path.parent != PRED_DIR.resolve() or not path.is_file():
        raise ValidationError('预测文件不存在')
    return path


def _team_field(params, name, label):
    value = (params.get(name) or '').strip()
    if not value:
        raise ValidationError(f'{label} 不能为空')
    if value.startswith('-') or not TEAM_RE.match(value):
        raise ValidationError(f'{label} 含非法字符')
    return value


def _require_confirm(spec, params):
    if spec.get('confirm') and not _flag(params, 'confirm'):
        message = spec.get('confirm_message', '该操作会改写标定/参数文件, 请勾选确认后再执行')
        raise ValidationError(message)


def _build_predict(params):
    inp = _text(params, 'input', '批次/场次')
    mode = _choice(params, 'mode', '模式', ('predict', 'update'), 'predict')
    cmd = _python('predict.py') + [inp]
    if mode == 'update':
        cmd += ['--mode', 'update']
    return cmd, f'预测 {inp} ({mode})'


def _build_verify(params):
    inp = _text(params, 'input', '赛果批次/场次')
    return _python('verify.py') + [inp], f'验证 {inp}'


def _build_update(params):
    inp = _text(params, 'input', '编号日期 + 场次')
    return _python('update.py') + [inp], f'更新 {inp}'


def _simulation_stake(params):
    raw = params.get('stake', 100)
    try:
        amount = float(raw)
    except (TypeError, ValueError):
        raise ValidationError('每注金额必须是数字') from None
    if not isfinite(amount) or amount < 2 or amount % 2:
        raise ValidationError('每注金额必须是 2 元或以上的 2 元整数倍')
    return f'{amount:g}'


def _build_simulate(params):
    inp = _text(params, 'input', '日期或周几', required=False)
    stake = _simulation_stake(params)
    cmd = _python('v215_simulate.py') + ([inp] if inp else []) + ['--stake', stake]
    return cmd, f'模拟投注 {inp or "(最新预测)"} (每注{stake}元)'


def _build_guide(params):
    name = (params.get('file') or '').strip()
    cmd = _python('gen_bet_guide_html.py')
    if name:
        cmd.append(str(_pred_path(params)))
        return cmd, f'投注指南 {name}'
    return cmd, '投注指南 (最新预测)'


def _build_doctor(_params):
    return _python('run.py') + ['doctor'], '环境自检 doctor'


def _build_drift(_params):
    return _python('gen_drift_state.py'), 'CUSUM 漂移响应生成'


def _build_recalibrate(_params):
    return _python('recalibrate_model.py'), '高级标定重算'


def _build_cusum(params):
    cmd = _python('cusum_recheck.py')
    if _flag(params, 'apply'):
        cmd.append('--apply')
    return cmd, 'CUSUM 复检' + (' (apply)' if '--apply' in cmd else '')


def _build_recheck(_params):
    return (_python('scripts/recheck.py'),
            '定期复查 (陷阱实测 + 三个影子评估)')


def _build_storage_doctor(_params):
    return (_python('scripts/storage_doctor.py') + ['--write'],
            '存储健康检查 (只读数据库, 写健康报告)')


def _build_storage_migrate_plan(_params):
    return (_python('scripts/storage_migrate.py') +
            ['--workspace', str(WORKSPACE), '--write'],
            '迁移计划 (只读数据库, 自动备份未执行)')


def _build_storage_migrate_apply(_params):
    return (_python('scripts/storage_migrate.py') +
            ['--workspace', str(WORKSPACE), '--apply', '--yes', '--write'],
            '确认执行存储迁移 (逐库自动备份)')


def _build_v2_backtest(_params):
    return (_python('scripts/v2_backtest.py') + ['--write'],
            'V2 时间外回测 (市场基线 vs 影子模型)')


def _build_v2_train_artifacts(_params):
    return (_python('scripts/v2_train_artifacts.py'),
            'V2 影子工件训练 (不切生产)')


def _build_retrain(_params):
    return _python('model_upgrades.py'), '模型重训'


def _build_teamnames(params):
    canon = _team_field(params, 'canon', '标准队名')
    alias = _team_field(params, 'alias', '别名')
    source = (params.get('source') or 'leisu').strip() or 'leisu'
    if not SOURCE_RE.match(source):
        raise ValidationError('来源只允许字母/数字/下划线/短横')
    return (_python('team_names.py') + ['add', canon, alias, source],
            f'队名维护 {alias} → {canon}')


def _build_discover(_params):
    return (_python('scripts/discover_batches.py'), '自动发现竞彩在售批次')


def _build_publish(params):
    cmd = _python('scripts/publish_site.py')
    if _flag(params, 'dry_run'):
        cmd.append('--dry-run')
    return cmd, '发布数据产物并触发 Pages 部署'


ACTIONS = {
    'predict': {
        'label': '预测', 'group': '核心流程', 'builder': _build_predict,
        'desc': '全新预测或按更新模式重算, 生成 pred_*.json 与 PDF',
        'fields': [
            {'name': 'input', 'label': '批次/场次', 'type': 'text', 'required': True,
             'placeholder': '261121周六001-020 或 周六001-003'},
            {'name': 'mode', 'label': '模式', 'type': 'select', 'default': 'predict',
             'options': [['predict', '全新预测'], ['update', '更新预测']]},
        ],
    },
    'verify': {
        'label': '验证', 'group': '核心流程', 'builder': _build_verify,
        'desc': '抓取赛果 → 比对 → 写回归库并生成验证报告',
        'fields': [
            {'name': 'input', 'label': '赛果批次/场次', 'type': 'text', 'required': True,
             'placeholder': '261120 或 周五001-006'},
        ],
    },
    'update': {
        'label': '更新', 'group': '核心流程', 'builder': _build_update,
        'desc': '增量更新赔率并与上次预测比对',
        'fields': [
            {'name': 'input', 'label': '编号日期 + 场次', 'type': 'text', 'required': True,
             'placeholder': '261121 001,002'},
        ],
    },
    'simulate': {
        'label': '模拟投注', 'group': '核心流程', 'builder': _build_simulate,
        'desc': '按预测星级/概率选场并生成串关注单; 默认每注100元, 多注票按注数累计',
        'fields': [
            {'name': 'input', 'label': '日期或周几 (可空)', 'type': 'text',
             'placeholder': '2026-11-21 或 周六'},
            {'name': 'stake', 'label': '每注金额 (元)', 'type': 'number', 'default': 100,
             'min': 2, 'step': 2, 'required': True},
        ],
    },
    'guide': {
        'label': '投注指南', 'group': '产出', 'builder': _build_guide,
        'desc': '生成星级口径 HTML 注单; 不选文件则用最新预测',
        'fields': [
            {'name': 'file', 'label': '预测文件', 'type': 'select', 'options': 'predictions',
             'placeholder': '留空=最新'},
        ],
    },
    'doctor': {
        'label': '环境自检', 'group': '运维', 'builder': _build_doctor,
        'desc': '依赖/数据库/参数/环境变量/网络连通检查',
        'fields': [],
    },
    'drift': {
        'label': '漂移响应', 'group': '运维', 'builder': _build_drift,
        'desc': '从回归库重新计算 CUSUM 漂移乘数并写入 drift_state.json',
        'fields': [],
    },
    'cusum': {
        'label': 'CUSUM 复检', 'group': '运维', 'builder': _build_cusum,
        'desc': '复检模型漂移; 勾选 apply 才会写库/文件',
        'fields': [
            {'name': 'apply', 'label': '写回结果 (--apply)', 'type': 'checkbox'},
        ],
    },
    'recalibrate': {
        'label': '标定重算', 'group': '运维', 'builder': _build_recalibrate,
        'desc': '重算高级标定因子并改写 advanced_calibration.json',
        'confirm': True, 'fields': [],
    },
    'recheck': {
        'label': '定期复查', 'group': '运维', 'builder': _build_recheck,
        'desc': '刷新陷阱实测, 并跑 HHAD降权/选场口径/概率校准三个影子评估 (只读, 不改生产)',
        'fields': [],
    },
    'storage_doctor': {
        'label': '存储健康检查', 'group': '运维', 'builder': _build_storage_doctor,
        'desc': '只读检查完整性/迁移/索引/孤儿数据, 写 predictions/storage_health.json; 不迁移或清数据',
        'fields': [],
    },
    'storage_migrate_plan': {
        'label': '迁移计划', 'group': '运维', 'builder': _build_storage_migrate_plan,
        'desc': '只读核对版本/名称/checksum/user_version 并列出待迁移项; 无台账老库会阻塞，不自动接管',
        'fields': [],
    },
    'storage_migrate_apply': {
        'label': '确认执行迁移', 'group': '运维', 'builder': _build_storage_migrate_apply,
        'desc': '仅在计划无阻塞时逐库执行; 写库前自动备份，失败回滚当前库事务',
        'confirm': True,
        'confirm_message': '该操作会迁移数据库结构，执行前自动备份，请勾选确认后再执行',
        'fields': [],
    },
    'v2_backtest': {
        'label': 'V2时间外回测', 'group': '运维', 'builder': _build_v2_backtest,
        'desc': '滚动训练市场锚定影子模型并写 predictions/v2_backtest.json (不切生产)',
        'fields': [],
    },
    'v2_train_artifacts': {
        'label': 'V2影子工件训练', 'group': '运维', 'builder': _build_v2_train_artifacts,
        'desc': '按已通过门控的回测配置训练 predictions/v2 影子工件 (仍为影子, 不切生产)',
        'fields': [],
    },
    'retrain': {
        'label': '模型重训', 'group': '运维', 'builder': _build_retrain,
        'desc': '重训赔率/DC/置信度/平局窗口参数 (耗时较长)',
        'confirm': True, 'fields': [],
    },
    'teamnames': {
        'label': '队名维护', 'group': '数据', 'builder': _build_teamnames,
        'desc': '向队名别名库追加一条映射',
        'fields': [
            {'name': 'canon', 'label': '标准队名', 'type': 'text', 'required': True},
            {'name': 'alias', 'label': '别名', 'type': 'text', 'required': True},
            {'name': 'source', 'label': '来源', 'type': 'text', 'default': 'leisu'},
        ],
    },
    'discover': {
        'label': '发现批次', 'group': '数据', 'builder': _build_discover,
        'desc': '调用体彩 API 发现当前在售批次, 标记尚未预测的批次',
        'fields': [],
    },
    'publish': {
        'label': '发布到 Pages', 'group': '产出', 'builder': _build_publish,
        'desc': '提交数据产物并推送到 main, 触发 GitHub Pages 自动部署 (只提交白名单数据)',
        'fields': [
            {'name': 'dry_run', 'label': '仅检查不发布', 'type': 'checkbox'},
        ],
    },
}


def public_actions():
    """给前端的动作说明 (不含 .py 实现细节)"""
    out = []
    for key, spec in ACTIONS.items():
        out.append({
            'id': key, 'label': spec['label'], 'group': spec['group'],
            'desc': spec.get('desc', ''), 'confirm': bool(spec.get('confirm')),
            'confirm_message': spec.get('confirm_message', ''),
            'fields': spec['fields'],
        })
    return out


def build_command(action, params):
    spec = ACTIONS.get(action)
    if spec is None:
        raise ValidationError(f'未知动作: {action}')
    if not isinstance(params, dict):
        raise ValidationError('参数必须是对象')
    _require_confirm(spec, params)
    return spec['builder'](params)
