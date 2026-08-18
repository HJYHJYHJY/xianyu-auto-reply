#!/usr/bin/env python3
"""
闲鱼扫码登录工具
基于API接口实现二维码生成和Cookie获取（参照myfish-main项目）
"""

import asyncio
import time
import uuid
import json
import re
from random import random
from typing import Optional, Dict, Any
import httpx
import qrcode
import qrcode.constants
from loguru import logger


def generate_headers():
    """生成请求头"""
    return {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36',
        'Accept': 'application/json, text/plain, */*',
        'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
        'Accept-Encoding': 'gzip, deflate, br',
        'Connection': 'keep-alive',
        'Sec-Fetch-Dest': 'empty',
        'Sec-Fetch-Mode': 'cors',
        'Sec-Fetch-Site': 'same-origin',
    }


class GetLoginParamsError(Exception):
    """获取登录参数错误"""


def _sanitize_params(params: dict) -> dict:
    """将参数中的布尔值/None转为aiohttp可接受的字符串"""
    out = {}
    for k, v in params.items():
        if isinstance(v, bool):
            out[k] = 'true' if v else 'false'
        elif v is None:
            out[k] = ''
        else:
            out[k] = v
    return out


class GetLoginQRCodeError(Exception):
    """获取登录二维码失败"""


class NotLoginError(Exception):
    """未登录错误"""


class QRLoginSession:
    """二维码登录会话"""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self.status = 'waiting'  # waiting, scanned, success, expired, cancelled, verification_required
        self.qr_code_url = None
        self.qr_content = None
        self.cookies = {}
        self.unb = None
        self.created_time = time.time()
        self.expire_time = 300  # 5分钟过期
        self.params = {}  # 存储登录参数
        self.verification_url = None  # 风控验证URL
        self.capture_running = False  # 验证窗口捕获任务是否运行中
        self.capture_error = None  # 验证窗口捕获错误信息

    def is_expired(self) -> bool:
        """检查是否过期"""
        return time.time() - self.created_time > self.expire_time

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'session_id': self.session_id,
            'status': self.status,
            'qr_code_url': self.qr_code_url,
            'created_time': self.created_time,
            'is_expired': self.is_expired()
        }


class QRLoginManager:
    """二维码登录管理器"""

    def __init__(self):
        self.sessions: Dict[str, QRLoginSession] = {}
        self.headers = generate_headers()
        self.host = "https://passport.goofish.com"
        self.api_mini_login = f"{self.host}/mini_login.htm"
        self.api_generate_qr = f"{self.host}/newlogin/qrcode/generate.do"
        self.api_scan_status = f"{self.host}/newlogin/qrcode/query.do"
        self.api_h5_tk = "https://h5api.m.goofish.com/h5/mtop.gaia.nodejs.gaia.idle.data.gw.v2.index.get/1.0/"

    def _cookie_marshal(self, cookies: dict) -> str:
        """将Cookie字典转换为字符串"""
        return "; ".join([f"{k}={v}" for k, v in cookies.items()])

    async def _get_mh5tk(self, session: QRLoginSession) -> dict:
        """获取m_h5_tk和m_h5_tk_enc

        注意：此接口使用aiohttp而非httpx——闲鱼网关对httpx的TLS指纹
        会返回ConnectError（风控级别），aiohttp可正常访问。
        """
        params = {
            "jsv": "2.7.2",
            "appKey": "34839810",
            "t": int(time.time()),
            "sign": "",
            "v": "1.0",
            "type": "originaljson",
            "accountSite": "xianyu",
            "dataType": "json",
            "timeout": 20000,
            "api": "mtop.gaia.nodejs.gaia.idle.data.gw.v2.index.get",
            "sessionOption": "AutoLoginOnly",
            "spm_cnt": "a21ybx.home.0.0",
        }

        import aiohttp
        async with aiohttp.ClientSession() as client:
            resp = await client.post(
                self.api_h5_tk, params=params, headers=self.headers,
                timeout=aiohttp.ClientTimeout(total=20),
            )
            cookies = {}
            for k, v in resp.cookies.items():
                cookies[k] = v.value
                session.cookies[k] = v.value
            return cookies

    async def _get_login_params(self, session: QRLoginSession) -> dict:
        """获取二维码登录时需要的表单参数"""
        params = {
            "lang": "zh_cn",
            "appName": "xianyu",
            "appEntrance": "web",
            "styleType": "vertical",
            "bizParams": "",
            "notLoadSsoView": False,
            "notKeepLogin": False,
            "isMobile": False,
            "qrCodeFirst": False,
            "stie": 77,
            "rnd": random(),
        }

        import aiohttp
        async with aiohttp.ClientSession() as client:
            resp = await client.get(
                self.api_mini_login,
                params=_sanitize_params(params),
                cookies=session.cookies,
                headers=self.headers,
                timeout=aiohttp.ClientTimeout(total=20),
            )
            text = await resp.text()

            # 正则匹配需要的json数据
            pattern = r"window\.viewData\s*=\s*(\{.*?\});"
            match = re.search(pattern, text)
            if match:
                json_string = match.group(1)
                view_data = json.loads(json_string)
                data = view_data.get("loginFormData")
                if data:
                    data["umidTag"] = "SERVER"
                    session.params.update(data)
                    return data
                else:
                    raise GetLoginParamsError("未找到loginFormData")
            else:
                raise GetLoginParamsError("获取登录参数失败")
    
    async def generate_qr_code(self) -> Dict[str, Any]:
        """生成二维码"""
        try:
            # 创建新的会话
            session_id = str(uuid.uuid4())
            session = QRLoginSession(session_id)

            # 1. 获取m_h5_tk
            await self._get_mh5tk(session)
            logger.info(f"获取m_h5_tk成功: {session_id}")

            # 2. 获取登录参数
            login_params = await self._get_login_params(session)
            logger.info(f"获取登录参数成功: {session_id}")

            # 3. 生成二维码
            import aiohttp
            async with aiohttp.ClientSession() as client:
                resp = await client.get(
                    self.api_generate_qr,
                    params=_sanitize_params(login_params),
                    headers=self.headers,
                    timeout=aiohttp.ClientTimeout(total=20),
                )
                results = await resp.json()

                if results.get("content", {}).get("success") == True:
                    # 更新会话参数
                    session.params.update({
                        "t": results["content"]["data"]["t"],
                        "ck": results["content"]["data"]["ck"],
                    })

                    # 获取二维码内容
                    qr_content = results["content"]["data"]["codeContent"]
                    session.qr_content = qr_content

                    # 生成二维码图片（base64格式）
                    qr = qrcode.QRCode(
                        version=5,
                        error_correction=qrcode.constants.ERROR_CORRECT_L,
                        box_size=10,
                        border=2,
                    )
                    qr.add_data(qr_content)
                    qr.make()

                    # 将二维码转换为base64
                    from io import BytesIO
                    import base64

                    qr_img = qr.make_image()
                    buffer = BytesIO()
                    qr_img.save(buffer, format='PNG')
                    qr_base64 = base64.b64encode(buffer.getvalue()).decode()
                    qr_data_url = f"data:image/png;base64,{qr_base64}"

                    session.qr_code_url = qr_data_url
                    session.status = 'waiting'

                    # 保存会话
                    self.sessions[session_id] = session

                    # 启动状态检查任务
                    asyncio.create_task(self._monitor_qr_status(session_id))

                    logger.info(f"二维码生成成功: {session_id}")
                    return {
                        'success': True,
                        'session_id': session_id,
                        'qr_code_url': qr_data_url
                    }
                else:
                    raise GetLoginQRCodeError("获取登录二维码失败")

        except Exception as e:
            logger.error(f"生成二维码失败: {e}")
            return {'success': False, 'message': f'生成二维码失败: {str(e)}'}
    
    async def _poll_qrcode_status(self, session: QRLoginSession) -> dict:
        """获取二维码扫描状态，返回解析后的JSON（aiohttp访问，避免TLS指纹拦截）"""
        import aiohttp
        async with aiohttp.ClientSession() as client:
            resp = await client.post(
                self.api_scan_status,
                data=_sanitize_params(session.params),
                cookies=session.cookies,
                headers=self.headers,
                timeout=aiohttp.ClientTimeout(total=20),
            )
            # 合并响应Set-Cookie到会话
            for k, v in resp.cookies.items():
                session.cookies[k] = v.value
            return await resp.json()

    async def _monitor_qr_status(self, session_id: str):
        """监控二维码状态"""
        try:
            session = self.sessions.get(session_id)
            if not session:
                return

            logger.info(f"开始监控二维码状态: {session_id}")

            # 监控登录状态
            max_wait_time = 300  # 5分钟
            start_time = time.time()

            while time.time() - start_time < max_wait_time:
                try:
                    # 检查会话是否还存在
                    if session_id not in self.sessions:
                        break

                    # 轮询二维码状态
                    resp = await self._poll_qrcode_status(session)
                    qrcode_status = (
                        resp.get("content", {})
                        .get("data", {})
                        .get("qrCodeStatus")
                    )

                    if qrcode_status == "CONFIRMED":
                        # 登录确认
                        if (
                            resp.get("content", {})
                            .get("data", {})
                            .get("iframeRedirect")
                            is True
                        ):
                            # 账号被风控，需要手机验证
                            # 首次检测到风控时记录验证URL并标记状态
                            if session.status != 'verification_required':
                                session.status = 'verification_required'
                                iframe_url = (
                                    resp.get("content", {})
                                    .get("data", {})
                                    .get("iframeRedirectUrl")
                                )
                                session.verification_url = iframe_url
                                logger.warning(f"账号被风控，需要手机验证: {session_id}, URL: {iframe_url}")
                            # 标记状态后继续轮询：
                            # 闲鱼风控会立即作废二维码（EXPIRED），但登录
                            # 将通过"浏览器验证窗口捕获Cookie"完成，见
                            # start_verification_capture()
                            await asyncio.sleep(0.8)
                            continue
                        else:
                            # 登录成功
                            session.status = 'success'

                            # 保存Cookie（响应Cookie已在_poll_qrcode_status中合并进会话）
                            if 'unb' in session.cookies:
                                session.unb = session.cookies['unb']

                            logger.info(f"扫码登录成功: {session_id}, UNB: {session.unb}")
                            break

                    elif qrcode_status == "NEW":
                        # 二维码未被扫描，继续轮询
                        continue

                    elif qrcode_status == "EXPIRED":
                        if session.status == 'verification_required':
                            # 风控触发后闲鱼会立即作废二维码（正常现象），
                            # 登录将通过"浏览器验证窗口捕获Cookie"方式完成，
                            # 因此保持 verification_required 状态等待用户验证
                            logger.info(f"二维码已被闲鱼作废（风控后正常现象），等待用户在验证窗口完成验证: {session_id}")
                            break
                        # 二维码已过期
                        session.status = 'expired'
                        logger.info(f"二维码已过期: {session_id}")
                        break

                    elif qrcode_status == "SCANED":
                        # 二维码已被扫描，等待确认
                        if session.status == 'waiting':
                            session.status = 'scanned'
                            logger.info(f"二维码已扫描，等待确认: {session_id}")
                    else:
                        if session.status == 'verification_required':
                            # 验证阶段可能出现未知状态，继续等待验证完成
                            await asyncio.sleep(0.8)
                            continue
                        # 用户取消确认
                        session.status = 'cancelled'
                        logger.info(f"用户取消登录: {session_id}")
                        break

                    await asyncio.sleep(0.8)  # 每0.8秒检查一次

                except Exception as e:
                    logger.error(f"监控二维码状态异常: {e}")
                    import traceback
                    logger.error(f"异常详情: {traceback.format_exc()}")
                    await asyncio.sleep(2)

            # 超时处理
            if session.status not in ['success', 'expired', 'cancelled', 'verification_required']:
                session.status = 'expired'
                logger.info(f"二维码监控超时，标记为过期: {session_id}")

        except Exception as e:
            logger.error(f"监控二维码状态失败: {e}")
            if session_id in self.sessions:
                self.sessions[session_id].status = 'expired'
    
    def get_session_status(self, session_id: str) -> Dict[str, Any]:
        """获取会话状态"""
        session = self.sessions.get(session_id)
        if not session:
            return {'status': 'not_found'}

        # 验证窗口捕获期间不过期，给用户留出完成验证的时间
        if session.is_expired() and session.status != 'success' and not session.capture_running:
            session.status = 'expired'

        result = {
            'status': session.status,
            'session_id': session_id
        }

        # 如果需要验证，返回验证URL
        if session.status == 'verification_required' and session.verification_url:
            result['verification_url'] = session.verification_url
            result['message'] = '账号被风控，需要手机验证'
            if session.capture_running:
                result['capture_running'] = True
            if session.capture_error:
                result['capture_error'] = session.capture_error

        # 如果登录成功，返回Cookie信息
        if session.status == 'success' and session.cookies and session.unb:
            result['cookies'] = self._cookie_marshal(session.cookies)
            result['unb'] = session.unb

        return result

    async def start_verification_capture(self, session_id: str) -> Dict[str, Any]:
        """启动风控验证窗口（服务器上弹出浏览器，验证后捕获登录Cookie）

        风控场景下，闲鱼在触发手机验证后会将二维码作废（EXPIRED），
        服务端继续轮询 query.do 无法再拿到登录结果。
        因此改为：在服务器本机用 Playwright 打开有头浏览器加载验证页面，
        用户在弹出的窗口中完成手机验证后，直接从该浏览器上下文捕获
        登录Cookie（unb 等），从而完成登录。
        """
        session = self.sessions.get(session_id)
        if not session:
            return {'success': False, 'message': '会话不存在或已过期'}
        if session.status != 'verification_required':
            return {'success': False, 'message': f'会话状态不正确: {session.status}'}
        if not session.verification_url:
            return {'success': False, 'message': '缺少验证URL'}
        if session.capture_running:
            return {'success': True, 'message': '验证窗口已在运行中'}

        session.capture_running = True
        session.capture_error = None
        asyncio.create_task(self._run_verification_capture(session))
        return {'success': True, 'message': '验证窗口已启动'}

    async def _run_verification_capture(self, session: QRLoginSession):
        """执行验证窗口捕获（后台任务）"""
        browser = None
        try:
            from playwright.async_api import async_playwright

            logger.info(f"启动风控验证窗口: {session.session_id}")
            async with async_playwright() as p:
                # 有头浏览器：用户需要在该窗口内完成手机验证
                browser = await p.chromium.launch(headless=False)
                context = await browser.new_context(
                    user_agent=self.headers.get('User-Agent'),
                    locale='zh-CN',
                    viewport={'width': 1280, 'height': 800},
                )

                # 注入扫码会话已获得的Cookie（m_h5_tk等），提高验证页兼容性
                seed_cookies = []
                for k, v in session.cookies.items():
                    seed_cookies.append({
                        'name': k,
                        'value': v,
                        'domain': '.goofish.com',
                        'path': '/',
                    })
                if seed_cookies:
                    try:
                        await context.add_cookies(seed_cookies)
                    except Exception as e:
                        logger.warning(f"注入种子Cookie失败: {e}")

                page = await context.new_page()
                try:
                    await page.goto(session.verification_url, wait_until='domcontentloaded', timeout=60000)
                except Exception as e:
                    logger.warning(f"验证页面加载异常（可能仍在跳转）: {e}")

                # 等待用户完成手机验证，轮询Cookie直到出现 unb（登录成功标志）
                start_time = time.time()
                max_wait = 300  # 5分钟
                success = False
                while time.time() - start_time < max_wait:
                    if page.is_closed():
                        logger.warning(f"验证窗口被用户关闭: {session.session_id}")
                        break
                    try:
                        cookies = await context.cookies()
                        cookie_map = {c['name']: c['value'] for c in cookies}
                        if 'unb' in cookie_map and cookie_map.get('unb'):
                            # 登录成功：捕获全部Cookie
                            session.cookies.clear()
                            for c in cookies:
                                session.cookies[c['name']] = c['value']
                            session.unb = cookie_map.get('unb')
                            session.status = 'success'
                            session.capture_running = False
                            logger.info(
                                f"手机验证完成，登录成功: {session.session_id}, "
                                f"UNB: {session.unb}, 共捕获 {len(cookies)} 个Cookie"
                            )
                            success = True
                            break
                    except Exception as e:
                        logger.warning(f"轮询验证窗口Cookie异常: {e}")
                    await asyncio.sleep(1)

                if not success:
                    session.capture_running = False
                    session.capture_error = '验证超时或窗口被关闭，请重试'
                    logger.warning(f"验证窗口捕获未完成: {session.session_id}")

        except Exception as e:
            logger.error(f"验证窗口捕获异常: {session.session_id}, {e}")
            import traceback
            logger.error(traceback.format_exc())
            session.capture_running = False
            session.capture_error = str(e)
        finally:
            if browser:
                try:
                    await browser.close()
                except Exception:
                    pass

    def cleanup_expired_sessions(self):
        """清理过期会话"""
        expired_sessions = []
        for session_id, session in self.sessions.items():
            if session.is_expired():
                expired_sessions.append(session_id)

        for session_id in expired_sessions:
            del self.sessions[session_id]
            logger.info(f"清理过期会话: {session_id}")

    def get_session_cookies(self, session_id: str) -> Optional[Dict[str, str]]:
        """获取会话Cookie"""
        session = self.sessions.get(session_id)
        if session and session.status == 'success':
            return {
                'cookies': self._cookie_marshal(session.cookies),
                'unb': session.unb
            }
        return None


# 全局二维码登录管理器实例
qr_login_manager = QRLoginManager()
