# wechat_group_bot.py — wxauto群聊机器人（活人号进群，UI自动化）
# 启动: uv run python frontends/wechat_group_bot.py
# 前提: PC微信已登录，且微信版本 3.9.11.x

import os, sys, re, threading, queue, time, socket, json
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TEMP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'temp')

from wxauto import WeChat
from agentmain import GeneraticAgent

# ── 配置 ──────────────────────────────────────────────────────
LISTEN_INTERVAL = 2          # 轮询间隔（秒）
SEND_COOLDOWN_BASE = 6       # 流式推送基础冷却（秒），递增防刷屏
MAX_STREAM_MSGS = 9          # 单任务最多流式推送条数
TASK_TIMEOUT = 300           # 单任务超时（秒）
MSG_MAX_LEN = 3000           # 单条消息最大字符数


# ── 全局状态 ──────────────────────────────────────────────────
task_aborted: dict = {}       # chat_name -> True
task_locks: dict = {}         # chat_name -> threading.Lock（每群一个任务锁）


# ── GenericAgent 实例 ─────────────────────────────────────────
agent = GeneraticAgent()
agent.verbose = False


# ── Markdown 清理（复刻 wechatapp.py）────────────────────────
TAG_PATS = [r'<' + t + r'>.*?</' + t + r'>' for t in ('thinking', 'tool_use')]
TAG_PATS.append(r'<file_content>.*?</file_content>')


def strip_md(text: str) -> str:
    """过滤微信不支持的 markdown 语法。"""
    def trunc_code(m):
        full = m.group()
        fence = re.match(r'`{3,}', full).group()
        rest = full[len(fence):-len(fence)]
        if '\n' not in rest:
            return full
        lang_line, _, body = rest.partition('\n')
        lines = body.split('\n')
        if len(lines) > 10:
            return f'{fence}{lang_line}\n' + '\n'.join(lines[:10]) + '\n...\n' + fence
        return full

    t = re.sub(r'(`{3,})[\s\S]*?\1', trunc_code, text)
    t = re.sub(r'!\[.*?\]\(.*?\)', '', t)
    t = re.sub(r'\[([^\]]+)\]\([^\)]+\)', r'\1', t)
    t = re.sub(r'^#{5,6}\s+', '', t, flags=re.M)
    t = re.sub(r'^\s*[-*+]\s+', '• ', t, flags=re.M)
    t = re.sub(r'^\s*\d+\.\s+', '', t, flags=re.M)
    t = re.sub(r'^\s*>\s?', '', t, flags=re.M)
    return re.sub(r'\n{3,}', '\n\n', t).strip()


def clean_output(text: str) -> str:
    """清理 Agent 输出中的噪音。"""
    t = re.sub(r'^\s*LLM Running \(Turn \d+\) \.{3}\s*$', '', text, flags=re.M)
    t = re.sub(r'^\s*🛠️\s*[A-Za-z_][A-Za-z0-9_]*\(.*$', '', t, flags=re.M)
    for p in TAG_PATS:
        t = re.sub(p, '', t, flags=re.DOTALL)
    t = re.sub(r'</?summary>', '', t)
    return re.sub(r'\n{3,}', '\n\n', strip_md(t)).strip()


# ── 群消息处理 ────────────────────────────────────────────────

def extract_text_from_msg(msg) -> str:
    """从 wxauto 消息对象提取纯文本。"""
    if isinstance(msg, str):
        return msg
    content = getattr(msg, 'content', '') or ''
    return str(content).strip()


def is_at_bot(msg, bot_name: str) -> bool:
    """判断消息是否 @了机器人。wxauto 可能把 @显示为 '@xxx' 或 '\u2005@xxx'。"""
    content = extract_text_from_msg(msg)
    if not content:
        return False
    # wxauto 3.9 中 @ 显示为：@机器人名 或 @机器人名
    return f'@{bot_name}' in content or f'@{bot_name}\u2005' in content or content.startswith(f'@{bot_name}')


def strip_at_prefix(content: str, bot_name: str) -> str:
    """去掉消息开头的 @机器人名。"""
    content = content.strip()
    for prefix in (f'@{bot_name}\u2005', f'@{bot_name} ', f'@{bot_name}'):
        if content.startswith(prefix):
            return content[len(prefix):].strip()
    return content


def handle_message(wx: WeChat, chat_name: str, msg, bot_name: str):
    """处理一条群消息：@检测 → 命令路由 → Agent 执行 → 回复。
    每个群独立加锁，同一时间只处理一个任务。"""
    # —— 加锁，防止同群并发 ——
    lock = task_locks.setdefault(chat_name, threading.Lock())
    if not lock.acquire(blocking=False):
        print(f'[WX] {chat_name} 正在处理上一个任务，跳过新消息', file=sys.__stdout__)
        return

    try:
        _handle_locked(wx, chat_name, msg, bot_name)
    finally:
        lock.release()


def _handle_locked(wx: WeChat, chat_name: str, msg, bot_name: str):
    raw_text = extract_text_from_msg(msg)
    text = strip_at_prefix(raw_text, bot_name)
    sender = getattr(msg, 'sender', '') or getattr(msg, 'sender_name', '') or '未知'

    print(f'[WX] [{chat_name}] {sender}: {text[:80]}', file=sys.__stdout__)

    if not text:
        return

    # —— 命令：/stop ——
    if text.strip() in ('/stop', '/abort'):
        agent.abort()
        task_aborted[chat_name] = True
        wx.SendMsg(f'@{sender} 已停止当前任务', chat_name)
        return

    # —— 命令：/llm ——
    if text.startswith('/llm'):
        args = text.split()
        if len(args) > 1:
            try:
                n = int(args[1])
                agent.next_llm(n)
                wx.SendMsg(f'@{sender} 已切换到 [{agent.llm_no}] {agent.get_llm_name()}', chat_name)
            except (ValueError, IndexError):
                wx.SendMsg(f'@{sender} 用法: /llm <0-{len(agent.list_llms())-1}>', chat_name)
        else:
            lines = [f"{'→' if cur else '  '} [{i}] {name}" for i, name, cur in agent.list_llms()]
            wx.SendMsg(f'@{sender}\nLLMs:\n' + '\n'.join(lines), chat_name)
        return

    # —— 正常任务 ——
    prompt = f"If you need to show files to user, use [FILE:filepath] in your response.\n\n{text}"
    task_aborted.pop(chat_name, None)

    dq = agent.put_task(prompt, source="wechat_group")

    # 流式推送
    sent_count = 0
    stream_idx = 0
    last_send_time = 0.0
    item = {}

    def do_send(content: str) -> bool | None:
        """发送文本到群。返回 True=已发送, False=已达上限, None=冷却中跳过。"""
        nonlocal stream_idx, last_send_time
        now = time.time()
        if stream_idx >= MAX_STREAM_MSGS or not content.strip():
            return False
        if stream_idx and now - last_send_time < SEND_COOLDOWN_BASE * stream_idx:
            return None
        content = f'@{sender} {content}'[:MSG_MAX_LEN]
        try:
            wx.SendMsg(content, chat_name)
            stream_idx += 1
            last_send_time = time.time()
            print(f'[WX] send ok len={len(content)} idx={stream_idx}', file=sys.__stdout__)
            return True
        except Exception as e:
            print(f'[WX] send err: {e}', file=sys.__stdout__)
            return False

    try:
        done_list = []
        turn = 1
        while True:
            item = dq.get(timeout=TASK_TIMEOUT)
            if 'done' in item:
                break
            if item.get('turn', turn) > turn:
                outputs = item.get('outputs', [])
                last_done = outputs[-2] if len(outputs) >= 2 else ''
                turn = item['turn']
                done_list.append(last_done)
            if len(done_list) > sent_count:
                merged = clean_output('\n\n'.join(done_list[sent_count:]))
                if do_send(merged):
                    sent_count = len(done_list)
    except queue.Empty:
        result = '[超时] 任务超过5分钟未完成'

    if 'done' in item:
        result = item['done']
        done_list = item.get('outputs', [])

    aborted = task_aborted.pop(chat_name, False)
    tag = '[已停止]' if aborted else '[任务已完成]'
    rest = clean_output('\n\n'.join(done_list[sent_count:] + ['\n\n' + tag]).strip())
    if rest:
        try:
            wx.SendMsg(f'@{sender} {rest}'[:MSG_MAX_LEN], chat_name)
        except Exception:
            pass

    # —— 文件发送 ——
    files = re.findall(r'\[FILE:([^\]]+)\]', result)
    bad_placeholders = {'filepath', '<filepath>', 'path', '<path>', 'file_path',
                        '<file_path>', '...'}
    files = [f for f in files if f.strip().lower() not in bad_placeholders]
    for fpath in set(files):
        if not os.path.isabs(fpath):
            fpath = os.path.join(_TEMP_DIR, fpath)
        if os.path.exists(fpath):
            try:
                wx.SendFiles(fpath, chat_name)
                print(f'[WX] sent file: {fpath}', file=sys.__stdout__)
            except Exception as e:
                print(f'[WX] send file err: {e}', file=sys.__stdout__)
        else:
            try:
                wx.SendMsg(f'@{sender} [文件不存在: {fpath}]', chat_name)
            except Exception:
                pass


# ── 主循环 ─────────────────────────────────────────────────────

def detect_bot_name(wx: WeChat) -> str:
    """检测机器人的微信昵称/备注。"""
    # 从会话列表中找自己的名称
    try:
        sessions = wx.GetSessionList()
        for s in sessions:
            # wxauto 的 Session 对象可能有 NickName、RemarkName 等属性
            name = getattr(s, 'NickName', '') or getattr(s, 'nickname', '') or ''
            if name:
                return name
    except Exception:
        pass
    # 回退：从 uiautomation 窗口标题提取
    try:
        import uiautomation as uia
        win = uia.WindowControl(Name='微信', ClassName='WeChatMainWndForPC')
        if win.Exists():
            return '微信'  # 最终回退
    except Exception:
        pass
    return ''


def run_loop(wx: WeChat):
    """主轮询循环：监听群消息，@了机器人则处理。"""
    print(f'[WX] 群聊机器人启动中...', file=sys.__stdout__)
    print(f'[WX] 正在获取会话列表...', file=sys.__stdout__)

    # 获取所有会话
    try:
        sessions = wx.GetSessionList()
        print(f'[WX] 找到 {len(sessions)} 个会话', file=sys.__stdout__)
    except Exception as e:
        print(f'[WX] 获取会话失败: {e}，继续尝试监听...', file=sys.__stdout__)

    # 检测自己的昵称
    bot_name = detect_bot_name(wx)
    if bot_name:
        print(f'[WX] 机器人识别为: {bot_name}', file=sys.__stdout__)
    else:
        print(f'[WX] 未能自动检测昵称，@检测可能不准确，请确保群成员用正确的名字 @你',
              file=sys.__stdout__)

    # 添加所有会话到监听列表
    try:
        for s in sessions:
            name = getattr(s, 'NickName', '') or getattr(s, 'name', '') or str(s)
            if name:
                wx.AddListenChat(who=name)
        print(f'[WX] 已添加 {len(sessions)} 个会话到监听列表', file=sys.__stdout__)
    except Exception as e:
        print(f'[WX] 添加监听失败: {e}', file=sys.__stdout__)

    print(f'[WX] 开始监听消息... (间隔 {LISTEN_INTERVAL}s)', file=sys.__stdout__)

    seen_msgs = set()  # (chat_name, content, sender) 去重

    while True:
        try:
            new_msgs = wx.GetListenMessage()
            for chat in new_msgs:
                chat_name = getattr(chat, 'NickName', '') or getattr(chat, 'name', '') or str(chat)
                if not chat_name:
                    continue
                msg_list = new_msgs.get(chat, [])
                for msg in msg_list:
                    # 跳过系统消息和自己发的消息
                    mtype = getattr(msg, 'type', '')
                    if mtype in ('sys', 'self'):
                        continue

                    content = extract_text_from_msg(msg)
                    sender = getattr(msg, 'sender', '') or ''

                    # 去重
                    msg_id = (chat_name, content[:100], sender)
                    if msg_id in seen_msgs:
                        continue
                    seen_msgs.add(msg_id)
                    if len(seen_msgs) > 10000:
                        seen_msgs = set(list(seen_msgs)[-2000:])

                    # 判断是否 @了机器人
                    if bot_name and not is_at_bot(msg, bot_name):
                        continue

                    # 在新线程中处理，避免阻塞监听
                    threading.Thread(
                        target=handle_message,
                        args=(wx, chat_name, msg, bot_name),
                        daemon=True
                    ).start()

        except KeyboardInterrupt:
            print('[WX] 退出', file=sys.__stdout__)
            break
        except Exception as e:
            print(f'[WX] 监听异常: {e}，3s后重试', file=sys.__stdout__)
            time.sleep(3)

        time.sleep(LISTEN_INTERVAL)


# ── 入口 ──────────────────────────────────────────────────────

if __name__ == '__main__':
    # 单实例锁
    try:
        _lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        _lock.bind(('127.0.0.1', 19532))
    except OSError:
        print('[WeChat Group Bot] 已有实例在运行，退出。')
        sys.exit(1)

    # 日志
    _logf = open(os.path.join(os.path.dirname(os.path.dirname(__file__)),
                              'temp', 'wechat_group_bot.log'),
                 'a', encoding='utf-8', buffering=1)
    sys.stdout = sys.stderr = _logf
    print(f'[NEW] 群聊机器人启动 {time.strftime("%m-%d %H:%M")}')

    # 启动 Agent 线程
    threading.Thread(target=agent.run, daemon=True).start()

    # 初始化 wxauto，连接 PC 微信
    wx = WeChat()
    run_loop(wx)
