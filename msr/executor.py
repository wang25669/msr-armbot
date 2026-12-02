"""阶段执行器。API 侧(签到/阅读/Edge打卡)与浏览器侧(搜索/每日活动/打卡任务/日常活动/视觉打卡)。"""
import json
import os
import random
import secrets
import time
import uuid

from msr import browser, fingerprint
from msr.browser import navigate



# ---------------- 固定常量 (2026-11-11 从控制台参数固化, 用户要求不再可调) ----------------
READ_ARTICLES_TARGET = 10        # App 资讯阅读每日目标篇数 (mobile.read_article_count 原默认 10)
EDGE30M_REPORTS = 6              # Edge 30 分钟打卡上报次数 (每次约 5 分钟)
ACTIVATE_TIMEOUT_SECONDS = 30    # 激活后回读 *_flight 的上限秒数 (实测 6 秒生效; 30 秒 = 5 倍余量)
ACTIVATE_MAX_POLLS = 3           # 激活后最多轮询次数 (每次间隔 act_timeout//3 = 10s)
URL_OPEN_ROUTE = 'new'           # explore/moreactivities 默认走 url_open handler; legacy 仅由阶段10回补显式传入


def _log_report_response(name, config, resp, idx):
    """把 /me/activities 心跳返回体的要点落日志, 供"上报成功但不计分"归因。

    2026-12-02 实测: 同一账号 03:19 与 16:23 两批各 6 次心跳, 前者当天 0 分、
    后者 +30 分钟, 但旧日志只有 `act=xxxxxxx`, 事后无法区分"服务端按已关闭窗口
    丢弃"与"收下但不计数"。这里把 attributes 里的 progress/complete 打出来;
    没有 attributes 就打响应片段, 保证下次能直接定性而不是靠猜。
    """
    try:
        act = {}
        if isinstance(resp, dict):
            act = ((resp.get('response') or {}).get('activity') or {})
        attrs = act.get('attributes') if isinstance(act, dict) else None
        if isinstance(attrs, dict) and ('progress' in attrs or 'complete' in attrs):
            config.log(name, 'report%d 响应: progress=%s/%s complete=%s'
                       % (idx, attrs.get('progress'), attrs.get('max'), attrs.get('complete')))
            return
        raw = json.dumps(resp, ensure_ascii=False) if isinstance(resp, dict) else str(resp)
        config.log(name, 'report%d 响应无 attributes, 原文: %s' % (idx, raw[:200]))
    except Exception as ex:
        config.log(name, 'report%d 响应解析失败(忽略): %s' % (idx, str(ex)[:60]))


def _mark_edge_reported(config, name, pr):
    """记下"本奖励日已上报过 Edge 心跳", 供同日去重(手动重跑/误触发不重复报 30 分钟)。

    只在服务端真的记上时才调 —— 未计分还写键, 会把阶段10 的回补判成"今天已报"而挡死。
    日期按账号市场算: SG 号按本地 0 点切日, 一律用美西日期会把次日 02:53 的定时
    误判成"今天已报"而整轮跳过。
    """
    try:
        from msr.tasks import streaks as _sk
        rec = config.load_json(config.pfile(name, 'state.json'), {}) or {}
        rec['edge_last_report_day'] = _sk.reward_day(country=(pr or {}).get('country'))
        config.save_json(config.pfile(name, 'state.json'), rec)
    except Exception as ex:
        config.log(name, 'Edge 去重键写入失败(忽略): %s' % str(ex)[:60])


def run_api_phase(name, phase, token, pr, profile_path, config, api, proxy=None):
    """API 阶段执行，支持可选独立代理 proxy。"""
    rg = {'country': pr['country'], 'language': pr['language']}
    eh = api.edge_headers(token, rg)
    ah = api.app_headers(token, rg)
    c = rg['country'].lower()

    if phase in ('appcheckin', 'appchekin', 'app', 'checkin'):
        old = api.get_me(name, token, rg, proxy=proxy).get('balance')
        r = api.api(name, 'POST', '/me/activities', token, ah,
                    {'amount': 1, 'attributes': {}, 'id': str(uuid.uuid4()), 'type': 103,
                     'country': c, 'risk_context': {}, 'channel': 'SAAndroid'}, proxy=proxy)
        new = (r.get('response') or {}).get('balance', old)
        gained = (new or 0) - (old or 0)
        return '+%s' % gained

    if phase in ('appread', 'read'):
        from msr import settings
        st = settings.load_settings()
        target_count = READ_ARTICLES_TARGET
        w_min = int(st.get('mobile', {}).get('read_interval_min', 60))
        w_max = int(st.get('mobile', {}).get('read_interval_max', 120))

        total, done = 0, 0
        for i in range(target_count):
            old = api.get_me(name, token, rg, proxy=proxy).get('balance')
            r = api.api(name, 'POST', '/me/activities', token, ah,
                        {'amount': 1, 'id': secrets.token_hex(64), 'type': 101,
                         'attributes': {'offerid': 'ENUS_readarticle3_30points'}, 'country': c}, proxy=proxy)
            new = (r.get('response') or {}).get('balance', old)
            g = (new or 0) - (old or 0)
            if g <= 0:
                if i == 0:
                    config.log(name, 'App阅读: 今日额度已满或暂无加分')
                else:
                    config.log(name, f'App阅读: 已达今日上限 (完成 {done} 篇, 累计 +{total} 分)')
                break
            total += g
            done = i + 1
            if i < target_count - 1:
                wait_sec = random.uniform(w_min, w_max)
                config.log(name, f'App阅读 [{done}/{target_count}篇]: 本篇+{g}分, 累计+{total}分, 等待 {wait_sec:.0f}s 模拟真实翻阅...')
                time.sleep(wait_sec)
            else:
                config.log(name, f'App阅读 [{done}/{target_count}篇]: 本篇+{g}分, 累计+{total}分 (全部完成)')
        return '%d篇+%d' % (done, total)


    if phase in ('edge30m', 'edge_api', 'edge'):
        # 2026-11-11 口径: Edge 打卡**照常发心跳** —— 激活后每天都有, 项目每天只跑一次,
        # 所以正常情况下每天必定要跑一轮。payload 只在两处用:
        #   ① 判"有没有下发"(厂商不下发就别白跑);
        #   ② 心跳发完判"分数拿到没有"。
        # 不拿 payload 的 30/30 去跳过心跳: 那是服务端计数, 心跳才是把当天计分打进去的动作。
        promos = api.get_me(name, token, rg, proxy=proxy)
        flight = api.find_promo(promos, 'edge_browsing_streak_flight')
        elig = api.find_promo(promos, 'edge_browsing_streak_eligible')

        # 1. 若尚未获取打卡任务 flight，通过 HTTP API 信令向服务端发送资格激活请求 (零进程开销、无 Chromium 锁冲突)
        act_timeout = ACTIVATE_TIMEOUT_SECONDS
        if flight is None:
            offer_id = (elig.get('offerid') if elig else None) or 'edge_flight_1_ww_treatment'
            report_type = int(elig.get('report_offer_type', 714)) if elig else 714
            config.log(name, f'Edge 30分钟打卡尚未激活，正在发送资格激活信令 (offerid={offer_id}, type={report_type})...')
            try:
                api.api(name, 'POST', '/me/activities', token, eh,
                        {'amount': 1, 'attributes': {'offerid': offer_id},
                         'request_user_info': True, 'type': report_type}, proxy=proxy)
                # 激活后按 ACTIVATE_TIMEOUT_SECONDS 轮询回读 *_flight (硬判据, 出现即停)
                # 2026-11-11: 轮询加次数上限 —— 若 time.sleep 被外部替换为 no-op(单测/故障注入),
                # 纯 time.time() 的 deadline 会退化成紧忙等, 60 秒能跑上百万轮。
                deadline = time.time() + max(4, act_timeout)
                max_polls = ACTIVATE_MAX_POLLS
                polls = 0
                while time.time() < deadline and polls < max_polls:
                    polls += 1
                    time.sleep(max(1, act_timeout // ACTIVATE_MAX_POLLS))
                    promos = api.get_me(name, token, rg, proxy=proxy)
                    flight = api.find_promo(promos, 'edge_browsing_streak_flight')
                    if flight:
                        config.log(name, 'Edge 30分钟打卡激活信令已生效，成功获取打卡任务 (DailyCheckIn_Edge)！')
                        break
                if not flight:
                    config.log(name, '激活信令 %ds 内未见 edge_browsing_streak_flight (activation 判定失败)' % act_timeout)
            except Exception as ex_act:
                config.log(name, f'Edge 30分钟打卡激活信令发送异常: {ex_act}')

        # 2. 若激活后仍未下发 flight，记录状态交由后续浏览器阶段交互或联动补跑
        if flight is None:
            _note = ''
            try:
                from msr.tasks import streaks as _stk
                _all = _stk.fetch_streaks(name, proxy=proxy)
                _e = (_all or {}).get('edge')
                _note = ('；payload 显示 edge=%s/%s 分钟' % (_e.get('completed'), _e.get('total'))
                         if _e else '；payload 也无 edge 对象')
            except Exception:
                pass
            config.log(name, '本账号在 API 侧未下发 Edge 浏览打卡任务 (flight 为空，如页面有卡片交由主浏览器页面激活后联动补跑)%s' % _note)
            return '未下发Edge任务(跳过)'

        # 防重复: 按**该账号的奖励日**去重 —— 同一奖励日内已上报过 Edge 心跳就跳过。
        # 正常每天一轮(相隔约 24h)不会命中; 手动重跑/误触发会命中,
        # 避免同一天对服务端重复报"30 分钟"(2026-11-11 曾因误跑过一轮)。
        # 2026-12-02: 日期按账号市场算(streaks.reward_day(country)), 不能一律美西 ——
        # SG 号按本地 0 点切日, 用美西日期会把次日 02:53 的定时误判成"今天已报"而跳过。
        try:
            from msr.tasks import streaks as _skr
            _today = _skr.reward_day(country=(pr or {}).get('country'))
            _rec = config.load_json(config.pfile(name, 'state.json'), {}) or {}
            _last_day = _rec.get('edge_last_report_day')
            if _last_day and _today and _last_day == _today:
                config.log(name, 'Edge 心跳本奖励日(%s)已上报过, 跳过(防重复上报)' % _today)
                return 'Edge跳过(%s 已上报)' % _today
        except Exception as _ex:
            config.log(name, 'Edge 重复上报检查异常(忽略): %s' % str(_ex)[:60])

        if str(flight.get('complete', '')).lower() == 'true':
            return '已完成'
        from msr import settings
        st_edge = settings.load_settings()
        # 2026-11-11 修复: 19591b4 删 fast_mode 时误删了这两行初始化(use-before-assign, NameError 只在真发心跳时炸)。
        edge_reports = EDGE30M_REPORTS
        interval = int(st_edge.get('mobile', {}).get('edge30m_interval', 305))
        # 2026-12-02: 补跑时不要无脑再发 6 次 —— 先按 /earn payload 算还缺几分钟,
        # 只补缺口(服务端每收一次上报 = +5 分钟)。payload 读不到或已满才退回 6 次。
        # 场景: 首轮 6 次心跳部分生效(如 15/30)时, 再发 6 次 = 一天报 60 分钟, 是风险特征。
        try:
            # 先看凭据文件是否在, 不在就不调 fetch_streaks —— 它会 config.pfile() 建目录,
            # 桩测(假账号名)不该在生产 HOME 下留 profile 目录。
            from msr import config as _cfg_gap
            if not os.path.isfile(os.path.join(_cfg_gap.HOME, 'profiles', name, 'cookie.json')):
                raise RuntimeError('no cookie.json')
            from msr.tasks import streaks as _stk_gap
            # promo 侧 progress>0 = 这一天服务端已经开始记账。只有这时才相信 payload 的分钟数:
            # 换日瞬间 payload 可能还是昨天的值(比如昨天 20/30), 拿它算缺口会少报, 直接丢分。
            _promo_p = 0
            try:
                _promo_p = int(str(flight.get('progress') or '0'))
            except Exception:
                _promo_p = 0
            if _promo_p > 0:
                _e_gap = (_stk_gap.fetch_streaks(name, proxy=proxy) or {}).get('edge') or {}
                # 服务端已记满今天(如刚补过一轮): 直接收工, 一次心跳都不再发。
                # 光看 promo 的 complete 不够 —— 它可能滞后仍在 False, 而 payload 已是 30/30。
                if _e_gap and _stk_gap.is_done(_e_gap):
                    config.log(name, 'Edge 服务端已记满 %s/%s(今日完成), 不再发心跳'
                               % (_e_gap.get('completed'), _e_gap.get('total')))
                    _mark_edge_reported(config, name, pr)
                    return '已完成(服务端 %s/%s)' % (_e_gap.get('completed'), _e_gap.get('total'))
                _done_gap = int(_e_gap.get('completed') or 0)
                _need_gap = int(_e_gap.get('total') or 0) - _done_gap
                if _need_gap > 0:
                    _r_gap = min(EDGE30M_REPORTS, max(1, -(-_need_gap // 5)))
                    if _r_gap < edge_reports:
                        config.log(name, 'Edge 今日已计 %d/%s 分钟, 本次只补 %d 次上报(缺口 %d 分钟)'
                                   % (_done_gap, _e_gap.get('total'), _r_gap, _need_gap))
                        edge_reports = _r_gap
        except Exception as ex_gap:
            config.log(name, 'Edge 缺口核算异常(按默认 %d 次上报): %s'
                       % (EDGE30M_REPORTS, str(ex_gap)[:60]))
        # 2026-11-11: fast_mode 已从整个项目删除 —— 上报间隔只认 settings.edge30m_interval,
        # 任何压缩路径都不再存在(历史事故: 6 次心跳压进 65 秒 = 1 分钟上报"30 分钟")。
        for i in range(edge_reports):
            aid = None
            rsp = None
            for attempt_no in range(3):
                r = api.api(name, 'POST', '/me/activities', token, eh,
                            {'amount': 1, 'attributes': {'offerid': flight.get('offerid')},
                             'request_user_info': True, 'type': int(flight.get('report_offer_type', 29))}, proxy=proxy)
                rsp = r
                try:
                    aid = r['response']['activity']['id']
                except (KeyError, TypeError):
                    aid = None
                if aid:
                    break
                config.log(name, 'report%d 第%d次响应缺activity, 30s后重发'
                           % (i + 1, attempt_no + 1))
                time.sleep(30)
            config.log(name, 'report%d act=%s 已上报' % (i + 1, (aid or '?')[:8]))
            _log_report_response(name, config, rsp, i + 1)
            if i < edge_reports - 1:
                read_wait = min(180, interval // 2)
                time.sleep(read_wait)
                st = api.find_promo(api.get_me(name, token, rg, proxy=proxy),
                                    'edge_browsing_streak_flight') or {}
                config.log(name, 'report%d 回读: progress=%s/%s complete=%s'
                           % (i + 1, st.get('progress'), st.get('max'), st.get('complete')))
                if str(st.get('complete')).lower() == 'true':
                    _mark_edge_reported(config, name, pr)
                    return '完成(%d次)' % (i + 1)
                time.sleep(max(0, interval - read_wait))
        time.sleep(600)
        resp = api.get_me(name, token, rg, proxy=proxy)
        st = api.find_promo(resp, 'edge_browsing_streak_flight') or {}
        bal = resp.get('balance')
        config.log(name, '最终回读: progress=%s/%s complete=%s 余额=%s'
                   % (st.get('progress'), st.get('max'), st.get('complete'), bal))
        # 复核只用 API 的 attributes（progress/max/complete）—— 这是服务端自己的记账，唯一真值源。
        # 2026-11-12: 原实现在心跳后还读 /earn payload 的 partner=edge 做二次复核，问题有两处：
        #   ① 同一事实两套真值源（payload 的 30/30 与 API 的 complete 等价），多一次 GET 就多一条失败路径；
        #   ② fetch_streaks 失败返回 None，调用处把 None 说成"payload无edge对象"——
        #      某新号2 当晚正是 payload 读取瞬断，实际该账号 30/30 今日已完成，结果串却报"无对象"。
        # 故 payload 复核已删，改为仅在 API 仍未 complete 时才读一次做归因诊断，读不到只记"未取到"。
        _api_ok = str(st.get('complete')).lower() == 'true'
        if not _api_ok:
            try:
                from msr.tasks import streaks as _stk
                _e = (_stk.fetch_streaks(name, proxy=proxy) or {}).get('edge')
                if _e:
                    config.log(name, '[归因诊断] payload 分钟进度 %s/%s, 今日完成=%s'
                               % (_e.get('completed'), _e.get('total'), _e.get('today_done')))
                else:
                    config.log(name, '[归因诊断] payload 未取到 edge 对象'
                                     '(可能是读取失败, 不代表账号没下发该任务)')
            except Exception as ex:
                config.log(name, '[归因诊断] payload 读取失败(忽略): %s' % str(ex)[:60])
        # 去重键只在**服务端真的记上了**才写: 未计分还写键, 会把阶段10 的回补直接挡死
        # (回补同一奖励日会被判"已上报过"而跳过) —— 那等于给失败盖成功章。
        if _api_ok:
            _mark_edge_reported(config, name, pr)
        else:
            config.log(name, 'Edge 本次未计分, 不写去重键(允许阶段10 回补)')
        if _api_ok:
            return 'Edge完成(%d次, API progress=%s/%s complete=True), 余额=%s' % (
                edge_reports, st.get('progress'), st.get('max'), bal)
        return ('Edge上报%d次, API progress=%s/%s complete=%s, 余额=%s(计分可能延迟)'
                % (edge_reports, st.get('progress'), st.get('max'), st.get('complete'), bal))

    return '未知API阶段'


def browser_cfg(config):
    """浏览器可配置项(从 settings.json 统一读取)。"""
    import os
    import shutil
    from msr import settings as S
    st = S.load_settings()
    b_cfg = st.get('browser', {})
    s_cfg = st.get('search', {})
    c_cfg = st.get('cards', {})
    default_bin = 'chromium'
    for cand in ('google-chrome', 'chromium', 'chromium-browser', 'edge', 'msedge'):
        if shutil.which(cand):
            default_bin = cand
            break
    return {
        'binary': b_cfg.get('binary') or os.environ.get('MSR_CHROMIUM', default_bin),
        'version': b_cfg.get('version') or os.environ.get('MSR_EDGE_VERSION', '141'),
        'search_budget_min': int(s_cfg.get('budget_minutes', 120)),
        'cards_budget_min': int(c_cfg.get('budget_minutes', 35)),
        'headless': b_cfg.get('headless', True),
        'disable_webrtc_leak': b_cfg.get('disable_webrtc_leak', True)
    }


def execute_single_browser_phase(phase, name, cdp, pr, ch, bc, config, logger, token=None, proxy=None,
                                 route_override=None):
    """在现有 CDP 会话中分发具体浏览器任务。"""
    from msr import tasks_browser as tb
    # route_override: 阶段10回补时强制走老路径(新 handler 失败后的安全网), 不改全局配置
    url_open_route = route_override or URL_OPEN_ROUTE
    p = phase.lower()
    if p in ('dailyset', 'quick'):
        # 2026-11-13: 删掉原来的"payload 一步判定"预判。它曾用一次 /earn 读取的
        # partner=dailyset 决定跳过, 但该 payload 片段不稳定(某US号 一轮内 23:36 有、23:48 无;
        # 某新号2 20:47 dailyset+visualsearch 同时缺), 结果 某US号/某新号2 当天 0/3 漏做。
        # dailyset 只有 3 张卡、几分钟成本, 一律进浏览器由页面卡片状态判定; 页面确认已完成会直接跳过。
        return tb.phase_dailyset(name, cdp, pr, ch=ch,
                                 budget_seconds=bc['cards_budget_min'] * 60,
                                 log=logger, proxy=proxy)
    if p in ('quests', 'quest', 'punchcard'):
        return tb.phase_quests(name, cdp, pr, ch=ch,
                               budget_seconds=bc['cards_budget_min'] * 60,
                               log=logger, proxy=proxy)
    if p in ('explore', 'exploreonbing'):
        if url_open_route == 'new':
            from msr.tasks.handlers import url_open
            logger('[P4] url_open 路由=new -> url_open.run_explore')
            return url_open.run_explore(name, cdp, pr, ch=ch, log=logger)
        return tb.phase_explore(name, cdp, pr, ch=ch, log=logger)
    if p in ('moreactivities', 'earn', 'more'):
        if url_open_route == 'new':
            from msr.tasks.handlers import url_open
            logger('[P4] url_open 路由=new -> url_open.run_moreactivities')
            return url_open.run_moreactivities(name, cdp, pr, ch=ch,
                                              budget_seconds=bc['cards_budget_min'] * 60,
                                              log=logger)
        return tb.phase_moreactivities(name, cdp, pr, ch=ch,
                                      budget_seconds=bc['cards_budget_min'] * 60,
                                      log=logger)
    if p in ('urlrewards', 'urlreward'):
        from msr.tasks.handlers import url_open
        from msr import api as _api
        return url_open.run_urlrewards(name, cdp, pr, ch=ch, log=logger, token=token,
                                       api=_api, config=config, proxy=proxy)
    if p in ('search', 'pcsearch'):
        return tb.phase_search(name, cdp, pr, ch=ch,
                               budget_seconds=bc['search_budget_min'] * 60,
                               log=logger, token=token, proxy=proxy)
    if p in ('visual', 'visualsearch'):
        # P6: 视觉搜索并入 handlers (原 msr/tasks_visual.py)
        from msr.tasks.handlers import visual as tasks_visual
        return tasks_visual.run(name, cdp, pr, log=logger, ch=ch,
                                used_path=None)
    if p in ('claim', 'pointclaim', 'claimpoints'):
        return tb.phase_claim(name, cdp, pr, ch=ch, log=logger)
    if p in ('perks', 'perk', 'activate', 'promotions', 'promotion'):
        return tb.phase_perks(name, cdp, pr, ch=ch, log=logger)
    return '未知浏览器阶段 %s' % phase


def stage_wait_seconds():
    """阶段之间的过渡等待: 固定随机 30~60 秒(2026-11-11 起不再走控制台参数)。"""
    return random.uniform(30.0, 60.0)


class BrowserSession:
    """账号专属独立 Chromium 会话生命周期管理。

    支持阶段 3-9 连续执行及阶段 10 容错回补共用同一浏览器会话，
    避免频繁起停浏览器造成的系统开销与延迟。
    """

    def __init__(self, name, token, pr, profile_path, config, proxy=None, cdp_port=None):
        self.name = name
        self.token = token
        self.pr = pr
        self.profile_path = profile_path
        self.config = config
        self.proxy = proxy
        self.cdp_port = cdp_port
        self.logger = lambda msg: config.log(name, msg)
        self.ch = None
        self.cdp = None
        self.tab = None
        self.bc = None
        self.newly_activated = []
        self.is_authenticated = False
        self.degraded_mode = False

    def start(self):
        from msr import browser, fingerprint
        self.bc = browser_cfg(self.config)
        chrome_dir = self.profile_path + '/chrome'

        fp = fingerprint.load_or_create(self.name, country=self.pr.get('country'))
        self.logger('应用账号专属硬件指纹: %s (%s, %s, %s核%dG, %dx%d, %s)' % (
            self.name, fp.get('os_name'), fp.get('webgl_renderer', '').split('Direct3D')[0].strip(),
            fp.get('hardware_concurrency'), fp.get('device_memory'),
            fp.get('screen_width'), fp.get('screen_height'), fp.get('timezone')
        ))

        self.ch = browser.Chromium(binary=self.bc['binary'], user_data_dir=chrome_dir,
                                   version=fp.get('edge_version', self.bc['version']), log=self.logger,
                                   proxy=self.proxy, cdp_port=self.cdp_port, fingerprint=fp,
                                   headless=self.bc.get('headless', True),
                                   disable_webrtc_leak=self.bc.get('disable_webrtc_leak', True))
        tabs = self.ch.start()
        self.tab = tabs[0] if tabs else self.ch.new_tab('about:blank')
        self.cdp = self.ch.attach(self.tab)
        self.ch.cleanup_extra_tabs(keep_tab_id=self.tab.get('id'))

        cookies = self.config.load_json(self.config.pfile(self.name, 'cookie.json'))
        if cookies:
            browser.inject_cookies(self.cdp, cookies, log=self.logger)

    def check_login_state(self, timeout=25, max_retries=1):
        """正向校验登录态：访问 rewards.bing.com 并等待水合提取可用积分。
        
        严格解耦网络/代理抖动与真正会话失效：
        - 网络报错 / 代理超时：返回 (False, None, 'NETWORK_ERROR')
        - 成功解析到可用积分 (>=0)：返回 (True, balance, 'OK')
        - 明确重定向到 login.live.com / welcome 或出现登录 CTA：返回 (False, None, 'SESSION_EXPIRED')
        """
        import time
        from msr import browser
        for attempt in range(max_retries + 1):
            try:
                self.logger(f'正在执行前置登录态正向测活 (第 {attempt + 1} 次)...')
                browser.navigate(self.cdp, 'https://rewards.bing.com/')
            except Exception as ex:
                self.logger(f'导航至 rewards.bing.com 异常: {ex}')
                if attempt < max_retries:
                    time.sleep(3)
                    continue
                return False, None, 'NETWORK_ERROR'

            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    curr_url = browser.ev(self.cdp, 'location.href', timeout=5) or ''
                    # 1. 检查 Chromium 网络/代理错误页 (如 ERR_PROXY_CONNECTION_FAILED)
                    if curr_url.startswith('chrome-error://') or 'ERR_' in curr_url:
                        self.logger(f'检测到 Chromium 网络/代理错误页面: {curr_url}')
                        if attempt < max_retries:
                            time.sleep(3)
                            break
                        return False, None, 'NETWORK_ERROR'

                    # 2. 检查是否重定向至微软登录网关
                    if any(k in curr_url for k in ('login.live.com', 'rewards.bing.com/welcome', 'fd/auth/signin')):
                        # 进一步确认页面是否加载了登录表单元素
                        is_login_page = browser.ev(self.cdp, '''(() => {
                            return Boolean(document.querySelector('#usernameEntry, #i0116, input[name=loginfmt], #passwordEntry, input[name=passwd], #idSIButton9') ||
                                           (document.body && (document.body.innerText.includes('Sign in') || document.body.innerText.includes('登录你的 Microsoft 帐户'))));
                        })()''', timeout=5)
                        if is_login_page:
                            self.logger(f'检测到页面已明确重定向至登录网关: {curr_url}')
                            return False, None, 'SESSION_EXPIRED'

                    # 3. 正向提取用户可用积分
                    bal = browser.ev(self.cdp, '''(() => {
                        const t = document.body ? document.body.innerText : '';
                        const m = t.match(/(?:可用积分|Available points|balance)[^\\d]*([\\d,]+)/i) || 
                                  t.match(/([\\d,]+)\\s*(?:可用积分|points)/i);
                        if (m) return parseInt(m[1].replace(/,/g, ''), 10);
                        const el = document.querySelector('#balance-card, [class*="balance"], [class*="pointsBreakdown"], #id_rc, [data-testid="user-points"]');
                        if (el) {
                            const m2 = (el.innerText || '').match(/([\\d,]+)/);
                            if (m2) return parseInt(m2[1].replace(/,/g, ''), 10);
                        }
                        return null;
                    })()''', timeout=5)

                    if bal is not None:
                        self.is_authenticated = True
                        self.logger(f'前置登录态测活成功: 账户当前积分={bal}')
                        return True, bal, 'OK'

                    # 4. 检查是否出现明确的游客提示 (未水合且显示登录按钮)
                    is_guest = browser.ev(self.cdp, '''(() => {
                        return Boolean(document.querySelector('#id_s, a[href*="fd/auth/signin"], a[href*="windows_live_id"]') &&
                                       !document.querySelector('#id_rh, #id_rc, #id_n, #b_idRh, .mee-icon-SkypeCircleCheck'));
                    })()''', timeout=5)
                    if is_guest and time.time() - (deadline - timeout) > 8:
                        self.logger('页面渲染完成但未包含用户身份信息且仅展示登录入口，确诊会话失效')
                        return False, None, 'SESSION_EXPIRED'

                except Exception:
                    pass
                time.sleep(1.5)

            if attempt < max_retries:
                self.logger('首轮测活未能提取积分，正在刷新页面重试...')
                time.sleep(2)
                continue

        return False, None, 'SESSION_EXPIRED'

    def in_situ_relogin(self, username, password, timeout=180):
        """在当前浏览器实例中原地执行全自动登录自愈 (不关进程、不重新拉起、零锁竞争)。"""
        from msr import auth
        self.logger(f'正在当前浏览器中原地执行自愈登录 (账号: {username})...')
        try:
            try:
                self.cdp.call('Network.clearBrowserCookies')
                self.cdp.call('Network.clearBrowserCache')
            except Exception:
                pass

            res = auth.login_with_credential(
                self.name, username, password,
                proxy=self.proxy,
                log_cb=self.logger,
                ch=self.ch,
                cdp=self.cdp,
                timeout=timeout
            )
            if res.get('status') == 'ok':
                self.is_authenticated = True
                self.logger('原地自愈登录成功！全套凭据已刷新就绪。')
                return True, res
            else:
                self.logger(f'原地自愈登录未成功: {res.get("message") or res.get("error")}')
                return False, res
        except Exception as ex:
            self.logger(f'原地自愈登录异常: {ex}')
            return False, {'status': 'error', 'error': str(ex)}

    def safe_writeback_cookies(self):
        """在会话结束时，安全提取最新多域 Cookie 并写回 cookie.json。"""
        if getattr(self, 'degraded_mode', False):
            self.logger('当前为降级模式，跳过 Cookie 回写以保护已有凭据备份')
            return False
        if not getattr(self, 'is_authenticated', False):
            self.logger('当前会话未处于已登录状态，跳过 Cookie 回写')
            return False
        if not self.cdp:
            return False

        from msr import cookies as cookie_mod
        try:
            cks = cookie_mod.extract_cookies_from_cdp(self.cdp, log=self.logger)
            diag = cookie_mod.validate_cookies(cks)
            if diag.get('has_auth_u'):
                cookie_mod.save_cookies_safely(self.name, cks, config=self.config, log=self.logger)
                return True
            else:
                self.logger('提取的 Cookie 缺少核心 _U 凭据，取消回写')
                return False
        except Exception as ex:
            self.logger(f'Cookie 回写异常(容忍): {ex}')
            return False

    def run_phases(self, phases, is_retry=False, route_override=None):
        results = {}
        try:
            from msr import browser as _br0
            self._nav_seen = _br0.nav_count()
        except Exception:
            self._nav_seen = 0
        if not is_retry and self.newly_activated:
            results['_newly_activated'] = self.newly_activated

        for idx, phase in enumerate(phases):
            prefix = ' [回补]' if is_retry else ''
            self.logger('>>> 开始浏览器阶段%s: %s' % (prefix, phase))
            try:
                r = execute_single_browser_phase(phase, self.name, self.cdp, self.pr, self.ch, self.bc, self.config, self.logger,
                                                 token=self.token, proxy=self.proxy,
                                                 route_override=route_override)
                results[phase] = r
                self.logger('<<< 浏览器阶段%s %s 完成: %s' % (prefix, phase, r))
            except Exception as ex:
                results[phase] = '失败(%s)' % str(ex)[:60]
                self.logger('!!! 浏览器阶段%s %s 异常: %s' % (prefix, phase, str(ex)[:120]))
            finally:
                cur_tid = self.cdp.path.split('/')[-1].split('?')[0] if (hasattr(self.cdp, 'path') and self.cdp.path) else (self.tab.get('id') if self.tab else None)
                if cur_tid:
                    self.ch.cleanup_extra_tabs(keep_tab_id=cur_tid)

                # 埋点: 本阶段 navigate 增量(整轮总数在 runner 收尾打印)
                try:
                    from msr import browser as _br
                    _st_nav = _br.nav_stats()
                    _delta = _st_nav['count'] - getattr(self, '_nav_seen', 0)
                    self._nav_seen = _st_nav['count']
                    self.logger('[埋点] 本阶段 navigate +%d 次(累计 %d 次)' % (_delta, _st_nav['count']))
                except Exception:
                    pass

                if phase != phases[-1]:
                    # 2026-11-11: 控制台"阶段间过渡等待"参数取消, 代码内固定为随机 30~60 秒
                    # (原 3~5 分钟可调)
                    wait_stage = stage_wait_seconds()
                    self.logger('阶段过渡: 等待 %.1f 秒后进入下一阶段...' % wait_stage)
                    time.sleep(wait_stage)

        return results

    def close(self):
        if self.ch:
            try:
                self.safe_writeback_cookies()
            except Exception as ex_wb:
                self.logger(f'Cookie 回写异常(容忍): {ex_wb}')
            try:
                cur_tid = self.cdp.path.split('/')[-1].split('?')[0] if (hasattr(self.cdp, 'path') and self.cdp.path) else (self.tab.get('id') if self.tab else None)
                if cur_tid:
                    self.ch.close_tab(cur_tid)
            except Exception:
                pass
            try:
                self.ch.stop()
            except Exception:
                pass
            self.ch = None
            self.logger('已完全关闭浏览器并释放当前账号 Profile 与系统内存')


def run_browser_session(name, phases, token, pr, profile_path, config, proxy=None, cdp_port=None,
                        route_override=None):
    """单浏览器会话: 起独立 profile headless chromium -> 注入账号专属指纹与 cookie -> 连续执行所有浏览器阶段 -> 彻底终结。

    返回 dict: {phase: result}。
    """
    sess = BrowserSession(name, token, pr, profile_path, config, proxy=proxy, cdp_port=cdp_port)
    try:
        sess.start()
        return sess.run_phases(phases, route_override=route_override)
    finally:
        sess.close()


