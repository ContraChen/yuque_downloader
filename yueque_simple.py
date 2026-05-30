#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
语雀文档附件下载器 - 极简脚本版 v1.0.0
无GUI依赖、轻量高效，适合快速批量下载附件
"""
import os
import re
import time
import json
import requests
from typing import List, Dict, Tuple

# ====================== 自定义配置区 ======================
# 所有参数默认空，自行填写即可
DOC_URL = ""
API_TOKEN = ""
COOKIE = ""
OUTPUT_DIR = ""
ZIP_NAME = ""
FILE_TYPES = ""
NAMING_TEMPLATE = ""

# 功能开关
CREATE_ZIP = True
SKIP_EXISTING = True
REQUEST_DELAY = 0.3
TIMEOUT = 300

# 三级默认标题
DOC_DEFAULT_TITLE = ""
CAT_DEFAULT_TITLE = ""
SEC_DEFAULT_TITLE = ""
# =========================================================

# 失败文件存储路径
FAILED_FILES_PATH = "failed_files.json"

class SimpleYuqueDownloader:
    """极简版语雀下载核心类"""
    def __init__(self):
        self.doc_title = ""
        self.parsed_list = []
        self.failed_list = []

    def get_headers(self) -> Dict:
        """请求头配置"""
        return {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "X-Auth-Token": API_TOKEN,
            "Cookie": COOKIE,
            "Referer": "https://www.yuque.com/"
        }

    def parse_url(self, url: str) -> Tuple[str, str, str]:
        """解析语雀文档URL"""
        url = url.strip().rstrip("/")
        path_parts = [p for p in url.split("/") if p][-3:]
        if len(path_parts) != 3:
            raise ValueError("URL格式错误，正确格式：https://www.yuque.com/命名空间/知识库/文档ID")
        return path_parts[0], path_parts[1], path_parts[2]

    def get_doc_content(self, namespace: str, book: str, doc: str) -> str:
        """获取文档原始内容"""
        api_url = f"https://www.yuque.com/api/v2/repos/{namespace}/{book}/docs/{doc}"
        resp = requests.get(api_url, headers=self.get_headers(), timeout=30)
        resp.raise_for_status()
        res_data = resp.json()
        if res_data.get("status") == 401:
            raise ValueError("Token无效或过期")
        self.doc_title = res_data["data"].get("title", "未知文档")
        return res_data["data"].get("body", "")

    def parse_attachments(self, content: str):
        """解析文档内所有附件"""
        self.parsed_list.clear()
        title_pattern = re.compile(r'^(#+)\s+(.*?)$', re.MULTILINE)
        titles = [(len(t[1]), t[2], idx) for idx, t in enumerate(title_pattern.findall(content))]
        link_pattern = re.compile(r'\[(.+?)\]\((.+?)\)')
        links = link_pattern.findall(content)

        for idx, (origin_name, url) in enumerate(links):
            if not any(k in url for k in ["yuque.com/attachments", "yuque.com/p/", "larkoffice.com"]):
                continue

            filename = os.path.splitext(origin_name)[0]
            ext = os.path.splitext(origin_name)[1]
            current_line = content.find(f"[{origin_name}]({url})")

            doc_title = DOC_DEFAULT_TITLE or self.doc_title or "文档总览"
            category = CAT_DEFAULT_TITLE or "无分类"
            section = SEC_DEFAULT_TITLE or "未分类"

            match_titles = [t for t in titles if t[2] * 100 < current_line]
            if match_titles:
                sec_level, sec_name, _ = match_titles[-1]
                section = sec_name
                for lev, name, _ in reversed(match_titles[:-1]):
                    if lev < sec_level:
                        category = name
                        break

            self.parsed_list.append({
                "doc_title": doc_title,
                "category": category,
                "section": section,
                "index": idx + 1,
                "original": origin_name,
                "filename": filename,
                "ext": ext,
                "url": url
            })

        # 文件类型过滤
        if FILE_TYPES:
            filter_types = [t.strip().lower() for t in FILE_TYPES.split(",")]
            self.parsed_list = [x for x in self.parsed_list if x["ext"].lower() in filter_types]

    def gen_file_name(self, item: Dict) -> str:
        """生成自定义文件名"""
        default_temp = "{doc_title}-{category}-{section}-{index:02d} {original}"
        temp = NAMING_TEMPLATE.strip() or default_temp
        try:
            name = temp.format(
                doc_title=item["doc_title"],
                category=item["category"],
                section=item["section"],
                index=int(item["index"]),
                original=item["original"],
                filename=item["filename"],
                ext=item["ext"]
            )
            return re.sub(r'[\\/*?:"<>|]', "", name)
        except Exception:
            return f"{item['doc_title']}_{item['original']}"

    def download_single(self, item: Dict, save_path: str) -> Tuple[bool, str]:
        """下载单个文件"""
        file_name = self.gen_file_name(item)
        full_path = os.path.join(save_path, file_name)

        if SKIP_EXISTING and os.path.exists(full_path) and os.path.getsize(full_path) > 1000:
            return True, f"已跳过：{file_name}"

        try:
            resp = requests.get(
                item["url"],
                headers=self.get_headers(),
                timeout=TIMEOUT,
                stream=True,
                allow_redirects=True
            )
            resp.raise_for_status()
            if "text/html" in resp.headers.get("Content-Type", ""):
                raise Exception("Cookie无效，无法下载附件")

            with open(full_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)

            if os.path.getsize(full_path) < 100:
                os.remove(full_path)
                raise Exception("文件下载不完整")
            return True, file_name
        except Exception as e:
            return False, f"{file_name} | {str(e)}"

    def save_failed(self):
        """保存失败文件记录"""
        with open(FAILED_FILES_PATH, "w", encoding="utf-8") as f:
            json.dump(self.failed_list, f, ensure_ascii=False, indent=2)

    def load_failed(self) -> List[Dict]:
        """读取失败文件记录"""
        if not os.path.exists(FAILED_FILES_PATH):
            return []
        try:
            with open(FAILED_FILES_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []

    def retry_failed(self):
        """重试失败文件"""
        failed_data = self.load_failed()
        if not failed_data:
            print("✅ 无待重试的失败文件")
            return

        save_dir = OUTPUT_DIR or "./downloads"
        os.makedirs(save_dir, exist_ok=True)
        success = 0
        remain = []

        print(f"\n🔄 开始重试 {len(failed_data)} 个失败文件")
        for item in failed_data:
            ok, msg = self.download_single(item, save_dir)
            if ok:
                print(f"✅ {msg}")
                success += 1
            else:
                print(f"❌ {msg}")
                remain.append(item)
            time.sleep(REQUEST_DELAY)

        self.failed_list = remain
        self.save
