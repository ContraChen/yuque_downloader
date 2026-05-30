#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
语雀文档附件下载器 v1.0.0
功能：语雀文档批量附件下载、自定义命名、失败文件持久化重试
适配新版语雀PDF预览链接下载，完整GUI图形界面
"""
import os
import re
import sys
import json
import time
import threading
import zipfile
import requests
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext
from urllib.parse import urlparse
from typing import List, Tuple, Dict

# 版本号
VERSION = "1.0.0"

# 程序默认配置项
DEFAULT_CONFIG = {
    "api_token": "",
    "cookie": "",
    "doc_url": "",
    "output_dir": "",
    "zip_filename": "",
    "file_types": "",
    "create_zip": True,
    "skip_existing": True,
    "request_delay": 0.3,
    "timeout": 300,
    "naming_template": "",
    "doc_default_title": "",
    "cat_default_title": "",
    "sec_default_title": "",
}

# 失败文件持久化存储路径
FAILED_FILES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "failed_files.json")


class LinkTitleParser:
    """文档标题层级解析器，用于匹配附件所属章节、分类"""
    def __init__(self, config: Dict = None):
        self.config = config or DEFAULT_CONFIG
        self.titles: List[Tuple[int, str, int]] = []

    def _parse_titles(self, text: str) -> None:
        self.titles.clear()
        lines = text.splitlines()
        title_pattern = re.compile(r'^(#+)\s+(.*?)$')
        for line_num, line in enumerate(lines):
            line_stripped = line.strip()
            if not line_stripped:
                continue
            match = title_pattern.match(line_stripped)
            if match:
                title_level = len(match.group(1))
                title_content = match.group(2).strip()
                title_content = re.sub(r'[\\/*?:"<>|]', '', title_content)
                self.titles.append((title_level, title_content, line_num))

    def parse(self, text: str, file_types: List[str] = None, doc_title_from_api: str = "", naming_template: str = "") -> List[Tuple[str, str, str, str, str, str, str, str, str]]:
        self._parse_titles(text)
        links = []
        lines = text.splitlines()
        link_pattern = re.compile(r'^\[(.+?)\]\((.+?)\)$')
        for line_num, line in enumerate(lines):
            line_stripped = line.strip()
            if not line_stripped:
                continue
            match = link_pattern.match(line_stripped)
            if match:
                link_text = match.group(1).strip()
                link_url = match.group(2).strip()
                links.append((link_text, link_url, line_num))

        results = []
        file_counter = {}
        default_template = "{doc_title}-{category}-{section}-{index:02d} {original}"
        template = naming_template.strip() or default_template

        for original, url, link_line in links:
            if file_types and len(file_types) > 0:
                ext = os.path.splitext(original)[1].lower()
                if ext not in [ft.lower() for ft in file_types]:
                    continue

            filename = os.path.splitext(original)[0]
            ext = os.path.splitext(original)[1]

            prev_titles = [t for t in self.titles if t[2] < link_line]
            doc_title = doc_title_from_api if doc_title_from_api else (self.config["doc_default_title"] or "文档总览")
            category = self.config["cat_default_title"] or "无分类"
            section = self.config["sec_default_title"] or "未分类"

            if prev_titles:
                direct_level, direct_title, _ = prev_titles[-1]
                section = direct_title
                for level, title, _ in reversed(prev_titles[:-1]):
                    if level < direct_level:
                        category = title
                        break

            group_key = f"{doc_title}_{category}_{section}"
            file_counter[group_key] = file_counter.get(group_key, 0) + 1
            index = str(file_counter[group_key])

            try:
                preview_name = template.format(
                    doc_title=doc_title,
                    category=category,
                    section=section,
                    index=int(index),
                    original=original,
                    filename=filename,
                    ext=ext,
                )
                preview_name = re.sub(r'[\\/*?:"<>|]', '', preview_name)
            except Exception:
                preview_name = f"{doc_title}-{category}-{section}-{index} {original}"

            results.append((doc_title, category, section, index, original, filename, ext, url, preview_name))
        return results


class YuqueDownloader:
    """语雀附件下载核心逻辑类"""
    def __init__(self, config=None, log_callback=None, progress_callback=None):
        self.config = config or DEFAULT_CONFIG.copy()
        self.log = log_callback or (lambda msg: print(msg))
        self.progress = progress_callback or (lambda cur, total, msg: None)
        self._stop_flag = False
        self.parser = LinkTitleParser(self.config)
        self.parsed_files = []
        self.doc_title = ""

    def stop(self):
        self._stop_flag = True

    def parse_doc_url(self, url):
        url = url.strip().rstrip("/")
        parsed = urlparse(url)
        if "yuque.com" not in parsed.netloc:
            raise ValueError(f"不是语雀URL: {url}")
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if len(parts) < 3:
            raise ValueError(f"URL格式不正确，格式应为: https://www.yuque.com/namespace/book_slug/doc_slug")
        return parts[0], parts[1], parts[2]

    def get_doc_info(self, namespace, book_slug, doc_slug):
        headers = {'X-Auth-Token': self.config['api_token'], 'User-Agent': 'Mozilla/5.0'}
        url = f"https://www.yuque.com/api/v2/repos/{namespace}/{book_slug}/docs/{doc_slug}"
        resp = requests.get(url, headers=headers, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        if data.get('status') == 401:
            raise ValueError("API Token无效或已过期，请重新获取")
        doc_info = data.get('data', {})
        self.doc_title = re.sub(r'[\\/*?:"<>|]', '', doc_info.get('title', ''))
        return doc_info.get('body', ''), self.doc_title

    def parse_only(self):
        self._stop_flag = False
        self.parsed_files = []
        doc_url = self.config.get('doc_url', '').strip()
        if not doc_url:
            self.log("❌ 请填写语雀文档URL")
            return False

        try:
            namespace, book_slug, doc_slug = self.parse_doc_url(doc_url)
            self.log(f"📄 文档路径: {namespace}/{book_slug}/{doc_slug}")
        except ValueError as e:
            self.log(f"❌ URL解析失败: {e}")
            return False

        api_token = self.config.get('api_token', '').strip()
        if not api_token:
            self.log("❌ 请填写API Token")
            return False

        self.log("🔑 正在获取文档内容...")
        try:
            body, doc_title = self.get_doc_info(namespace, book_slug, doc_slug)
            self.log(f"✅ 文档标题: {doc_title}")
            self.log(f"✅ 文档内容获取成功（{len(body)} 字符）")
        except Exception as e:
            self.log(f"❌ API获取失败: {str(e)}")
            return False

        file_types_str = self.config.get('file_types', '').strip()
        file_types = [ft.strip() for ft in file_types_str.split(',') if ft.strip()] if file_types_str else []
        naming_template = self.config.get('naming_template', '').strip()
        
        try:
            self.parsed_files = self.parser.parse(body, file_types, doc_title, naming_template)
        except Exception as e:
            self.log(f"❌ 解析失败: {str(e)}")
            return False
        
        if not self.parsed_files:
            self.log("❌ 未找到任何附件链接")
            return False

        self.log(f"\n📋 共找到 {len(self.parsed_files)} 个附件文件")
        self.log("🔍 解析结果预览（前3个）:")
        for i, (doc_title, category, section, index, original, filename, ext, url, preview_name) in enumerate(self.parsed_files[:3]):
            self.log(f"   {i+1}. 层级: doc_title={doc_title} | category={category} | section={section}")
            self.log(f"       原文件: {original} | 文件名: {filename} | 后缀: {ext}")
            self.log(f"       生成文件名: {preview_name}")
        if len(self.parsed_files) > 3:
            self.log(f"   ... 还有 {len(self.parsed_files)-3} 个文件")
        
        self.log(f"\n✅ 解析完成，请确认文件名无误后点击【开始下载】")
        return True

    def download_file(self, url, save_path):
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Referer': 'https://www.yuque.com/',
            'Cookie': self.config['cookie'],
        }
        resp = requests.get(url, headers=headers, timeout=self.config.get('timeout', 300), stream=True, allow_redirects=True)
        resp.raise_for_status()
        if 'text/html' in resp.headers.get('Content-Type', ''):
            raise ValueError("Cookie已过期或无效，请重新获取完整Cookie")
        with open(save_path, 'wb') as f:
            for chunk in resp.iter_content(chunk_size=8192):
                if self._stop_flag:
                    raise InterruptedError("用户停止下载")
                f.write(chunk)
        file_size = os.path.getsize(save_path)
        if file_size < 100:
            os.remove(save_path)
            raise ValueError("下载的文件过小，可能不是有效文件")
        return file_size

    def create_zip(self, download_dir, zip_path):
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            for fname in sorted(os.listdir(download_dir)):
                fpath = os.path.join(download_dir, fname)
                if os.path.isfile(fpath):
                    zf.write(fpath, fname)
        return os.path.getsize(zip_path)

    def _save_failed_files(self, failed_list):
        """保存下载失败的文件信息到本地文件"""
        try:
            with open(FAILED_FILES_PATH, 'w', encoding='utf-8') as f:
                json.dump(failed_list, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def load_failed_files(self):
        """读取本地存储的失败文件信息"""
        if not os.path.exists(FAILED_FILES_PATH):
            return []
        try:
            with open(FAILED_FILES_PATH, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return []

    def retry_failed_files(self):
        """重试所有历史下载失败的文件"""
        failed_list = self.load_failed_files()
        if not failed_list:
            self.log("✅ 当前没有失败的文件")
            return True

        cookie = self.config.get('cookie', '').strip()
        if not cookie:
            self.log("❌ 下载需要Cookie，请填写后重试")
            return False

        output_dir = self.config.get('output_dir', '').strip() or "./downloads"
        output_dir = os.path.abspath(output_dir)
        os.makedirs(output_dir, exist_ok=True)
        self.log(f"📁 保存目录: {output_dir}")
        self.log(f"🔄 开始重试 {len(failed_list)} 个失败文件...")

        success_count = 0
        remaining_failed = []
        total = len(failed_list)
        default_template = "{doc_title}-{category}-{section}-{index:02d} {original}"
        template = self.config.get('naming_template', '').strip() or default_template

        for i, item in enumerate(failed_list):
            if self._stop_flag:
                self.log("\n⚠️ 下载已被用户停止")
                remaining_failed = failed_list[i:]
                break
            self.progress(i + 1, total, f"重试中: {item['original']}")

            doc_title = item['doc_title']
            category = item['category']
            section = item['section']
            index = item['index']
            original = item['original']
            filename = item['filename']
            ext = item['ext']
            url = item['url']

            try:
                new_name = template.format(
                    doc_title=doc_title,
                    category=category,
                    section=section,
                    index=int(index),
                    original=original,
                    filename=filename,
                    ext=ext,
                )
                new_name = re.sub(r'[\\/*?:"<>|]', '', new_name)
            except Exception:
                new_name = item['filename']

            file_path = os.path.join(output_dir, new_name)
            self.log(f"  [{i+1}/{total}] 🔄 重试: {new_name}")
            
            try:
                file_size = self.download_file(url, file_path)
                size_str = f"{file_size/1024/1024:.1f} MB" if file_size > 1024*1024 else f"{file_size/1024:.1f} KB"
                self.log(f"  ✅ 重试成功 ({size_str})")
                success_count += 1
            except Exception as e:
                self.log(f"  ❌ 仍然失败: {str(e)}")
                remaining_failed.append(item)

        self._save_failed_files(remaining_failed)
        self.log(f"\n{'='*50}")
        self.log(f"📊 重试统计: 成功{success_count}个 | 剩余失败{len(remaining_failed)}个")
        if len(remaining_failed) == 0:
            self.log("🎉 所有失败文件已全部下载成功！")
            if os.path.exists(FAILED_FILES_PATH):
                os.remove(FAILED_FILES_PATH)
        else:
            self.log(f"⚠️ 仍有 {len(remaining_failed)} 个文件失败，可再次点击重试")
        self.progress(total, total, "重试完成")
        return True

    def run_download(self):
        if not self.parsed_files:
            self.log("❌ 请先点击【解析预览】获取文件列表")
            return False

        cookie = self.config.get('cookie', '').strip()
        if not cookie:
            self.log("❌ 下载附件需要Cookie，请填写后重试")
            return False

        output_dir = self.config.get('output_dir', '').strip() or "./downloads"
        output_dir = os.path.abspath(output_dir)
        try:
            os.makedirs(output_dir, exist_ok=True)
        except Exception as e:
            self.log(f"❌ 创建目录失败: {str(e)}")
            return False
        self.log(f"📁 保存目录: {output_dir}")

        success_count = 0
        fail_count = 0
        failed_files = []
        total_size = 0
        skip_existing = self.config.get('skip_existing', True)
        delay = self.config.get('request_delay', 0.3)
        default_template = "{doc_title}-{category}-{section}-{index:02d} {original}"
        template = self.config.get('naming_template', '').strip() or default_template

        files = self.parsed_files
        total = len(files)
        for i, (doc_title, category, section, index, original, filename, ext, url, _) in enumerate(files):
            if self._stop_flag:
                self.log("\n⚠️ 下载已被用户停止")
                break
            self.progress(i + 1, total, f"下载中: {original}")

            try:
                new_name = template.format(
                    doc_title=doc_title,
                    category=category,
                    section=section,
                    index=int(index),
                    original=original,
                    filename=filename,
                    ext=ext,
                )
                new_name = re.sub(r'[\\/*?:"<>|]', '', new_name)
            except KeyError as e:
                self.log(f"  ❌ 命名模板变量错误: {e}，请检查模板格式")
                fail_count += 1
                failed_files.append({
                    'doc_title': doc_title, 'category': category, 'section': section,
                    'index': index, 'original': original, 'filename': filename, 'ext': ext, 'url': url,
                    'error': f"变量错误: {e}"
                })
                continue
            except Exception as e:
                self.log(f"  ❌ 文件名生成失败: {e}，使用默认命名")
                new_name = f"{doc_title}-{category}-{section}-{index} {original}"
                new_name = re.sub(r'[\\/*?:"<>|]', '', new_name)

            file_path = os.path.join(output_dir, new_name)

            if skip_existing and os.path.exists(file_path):
                try:
                    file_size = os.path.getsize(file_path)
                    if file_size > 1000:
                        self.log(f"  [{i+1}/{total}] ⏭️ 已存在: {new_name}")
                        success_count += 1
                        total_size += file_size
                        continue
                except Exception:
                    pass

            self.log(f"  [{i+1}/{total}] ⬇️ {new_name}")
            try:
                file_size = self.download_file(url, file_path)
                total_size += file_size
                size_str = f"{file_size/1024/1024:.1f} MB" if file_size > 1024*1024 else f"{file_size/1024:.1f} KB"
                self.log(f"  ✅ 完成 ({size_str})")
                success_count += 1
            except InterruptedError:
                break
            except Exception as e:
                self.log(f"  ❌ 失败: {str(e)}")
                fail_count += 1
                failed_files.append({
                    'doc_title': doc_title, 'category': category, 'section': section,
                    'index': index, 'original': original, 'filename': filename, 'ext': ext, 'url': url,
                    'error': str(e)
                })
                try:
                    if os.path.exists(file_path):
                        os.remove(file_path)
                except Exception:
                    pass
            if delay > 0:
                time.sleep(delay)

        if failed_files:
            self._save_failed_files(failed_files)
            self.log(f"\n💾 失败文件已保存，可点击【重新下载失败文件】按钮重试")
        elif os.path.exists(FAILED_FILES_PATH):
            os.remove(FAILED_FILES_PATH)

        self.log(f"\n{'='*50}")
        self.log(f"📊 下载统计: 成功{success_count}个 | 失败{fail_count}个 | 总大小{total_size/1024/1024:.1f} MB")

        if self.config.get('create_zip', True) and success_count > 0:
            try:
                zip_filename = self.config.get('zip_filename', '').strip() or "语雀附件下载"
                if not zip_filename.endswith('.zip'):
                    zip_filename += '.zip'
                zip_path = os.path.join(os.path.dirname(output_dir), zip_filename)
                self.log(f"\n📦 正在打包: {zip_path}")
                zip_size = self.create_zip(output_dir, zip_path)
                self.log(f"✅ 压缩包创建完成: {zip_size/1024/1024:.1f} MB")
            except Exception as e:
                self.log(f"❌ 打包失败: {str(e)}")

        self.progress(total, total, "下载完成")
        self.log(f"\n✅ 全部完成！")
        return True


class YuqueDownloaderGUI:
    """程序图形界面"""
    def __init__(self):
        self.root = tk.Tk()
        self.root.title(f"语雀文档附件下载器 v{VERSION}")
        self.root.geometry("820x850")
        self.root.minsize(750, 800)
        self.downloader = None
        self.download_thread = None
        self._build_ui()
        self._load_config()
        self._check_failed_files()

    def _check_failed_files(self):
        if os.path.exists(FAILED_FILES_PATH):
            try:
                with open(FAILED_FILES_PATH, 'r', encoding='utf-8') as f:
                    failed = json.load(f)
                if failed:
                    self._log(f"💡 检测到有 {len(failed)} 个历史失败文件，可点击【重新下载失败文件】重试")
            except Exception:
                pass

    def _build_ui(self):
        main_frame = ttk.Frame(self.root, padding=10)
        main_frame.pack(fill=tk.BOTH, expand=True)

        # 基本配置区
        config_frame = ttk.LabelFrame(main_frame, text="📋 基本配置", padding=10)
        config_frame.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(config_frame, text="文档URL:").grid(row=0, column=0, sticky=tk.W, pady=2)
        self.doc_url_var = tk.StringVar()
        ttk.Entry(config_frame, textvariable=self.doc_url_var, width=70).grid(row=0, column=1, sticky=tk.EW, pady=2, padx=(5,0))
        ttk.Label(config_frame, text="例: https://www.yuque.com/user/book/doc_slug", foreground="gray").grid(row=1, column=1, sticky=tk.W, padx=(5,0))

        ttk.Label(config_frame, text="API Token:").grid(row=2, column=0, sticky=tk.W, pady=2)
        self.api_token_var = tk.StringVar()
        ttk.Entry(config_frame, textvariable=self.api_token_var, width=70).grid(row=2, column=1, sticky=tk.EW, pady=2, padx=(5,0))
        ttk.Label(config_frame, text="语雀 → 设置 → 开发者 → 创建Token", foreground="gray").grid(row=3, column=1, sticky=tk.W, padx=(5,0))

        ttk.Label(config_frame, text="Cookie:").grid(row=4, column=0, sticky=tk.W, pady=2)
        cookie_frame = ttk.Frame(config_frame)
        cookie_frame.grid(row=4, column=1, sticky=tk.EW, pady=2, padx=(5,0))
        self.cookie_var = tk.StringVar()
        ttk.Entry(cookie_frame, textvariable=self.cookie_var, width=60).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(cookie_frame, text="📋粘贴", command=self._paste_cookie, width=6).pack(side=tk.LEFT, padx=(5,0))
        ttk.Label(config_frame, text="获取: 登录语雀→访问https://www.yuque.com/api/mine→F12→Network→复制Cookie", foreground="gray", wraplength=600).grid(row=5, column=1, sticky=tk.W, padx=(5,0))
        config_frame.columnconfigure(1, weight=1)

        # 输出设置区
        output_frame = ttk.LabelFrame(main_frame, text="💾 输出设置", padding=10)
        output_frame.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(output_frame, text="保存目录:").grid(row=0, column=0, sticky=tk.W, pady=2)
        dir_frame = ttk.Frame(output_frame)
        dir_frame.grid(row=0, column=1, sticky=tk.EW, pady=2, padx=(5,0))
        self.output_dir_var = tk.StringVar()
        ttk.Entry(dir_frame, textvariable=self.output_dir_var, width=55).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(dir_frame, text="浏览...", command=self._browse_dir, width=8).pack(side=tk.LEFT, padx=(5,0))

        ttk.Label(output_frame, text="ZIP文件名:").grid(row=1, column=0, sticky=tk.W, pady=2)
        self.zip_name_var = tk.StringVar()
        ttk.Entry(output_frame, textvariable=self.zip_name_var, width=70).grid(row=1, column=1, sticky=tk.EW, pady=2, padx=(5,0))

        ttk.Label(output_frame, text="文件类型:").grid(row=2, column=0, sticky=tk.W, pady=2)
        self.file_types_var = tk.StringVar()
        ttk.Entry(output_frame, textvariable=self.file_types_var, width=70).grid(row=2, column=1, sticky=tk.EW, pady=2, padx=(5,0))
        ttk.Label(output_frame, text="留空=下载所有类型，逗号分隔，例: .pdf,.docx,.wav", foreground="gray").grid(row=3, column=1, sticky=tk.W, padx=(5,0))

        options_frame = ttk.Frame(output_frame)
        options_frame.grid(row=4, column=0, columnspan=2, sticky=tk.W, pady=(3,0))
        self.create_zip_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(options_frame, text="下载完成后打包ZIP", variable=self.create_zip_var).pack(side=tk.LEFT, padx=(0,20))
        self.skip_existing_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(options_frame, text="跳过已下载文件（断点续传）", variable=self.skip_existing_var).pack(side=tk.LEFT)
        output_frame.columnconfigure(1, weight=1)

        # 命名规则区
        naming_frame = ttk.LabelFrame(main_frame, text="🏷️ 文件命名规则", padding=10)
        naming_frame.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(naming_frame, text="命名模板:").grid(row=0, column=0, sticky=tk.W, pady=2)
        self.naming_var = tk.StringVar()
        ttk.Entry(naming_frame, textvariable=self.naming_var, width=70).grid(row=0, column=1, sticky=tk.EW, pady=2, padx=(5,0))

        hint_text = "变量: {doc_title}=文档标题 | {category}=父标题上一级 | {section}=直接父标题 | {index}=序号 | {original}=完整文件名 | {filename}=不含后缀 | {ext}=后缀(含.)"
        ttk.Label(naming_frame, text=hint_text, foreground="#666666").grid(row=1, column=0, columnspan=2, sticky=tk.W, padx=(5,0))
        example_text = "示例: {filename}2{ext} → 音频2.wav（不会出现wav2）| 默认: {doc_title}-{category}-{section}-{index:02d} {original}"
        ttk.Label(naming_frame, text=example_text, foreground="gray").grid(row=2, column=0, columnspan=2, sticky=tk.W, padx=(5,0))

        fault_frame = ttk.Frame(naming_frame)
        fault_frame.grid(row=3, column=0, columnspan=2, sticky=tk.EW, pady=(5,0))
        ttk.Label(fault_frame, text="无文档标题默认:").pack(side=tk.LEFT)
        self.doc_default_var = tk.StringVar()
        ttk.Entry(fault_frame, textvariable=self.doc_default_var, width=12).pack(side=tk.LEFT, padx=(5,15))
        ttk.Label(fault_frame, text="无分类默认:").pack(side=tk.LEFT)
        self.cat_default_var = tk.StringVar()
        ttk.Entry(fault_frame, textvariable=self.cat_default_var, width=12).pack(side=tk.LEFT, padx=(5,15))
        ttk.Label(fault_frame, text="无父标题默认:").pack(side=tk.LEFT)
        self.sec_default_var = tk.StringVar()
        ttk.Entry(fault_frame, textvariable=self.sec_default_var, width=12).pack(side=tk.LEFT, padx=(5,0))
        naming_frame.columnconfigure(1, weight=1)

        # 进度区
        progress_frame = ttk.LabelFrame(main_frame, text="📊 进度", padding=8)
        progress_frame.pack(fill=tk.X, pady=(0, 6))
        self.progress_bar = ttk.Progressbar(progress_frame, mode='determinate')
        self.progress_bar.pack(fill=tk.X, pady=(0, 3))
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(progress_frame, textvariable=self.status_var).pack(anchor=tk.W)

        # 日志区
        log_frame = ttk.LabelFrame(main_frame, text="📝 运行日志", padding=5)
        log_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        self.log_text = scrolledtext.ScrolledText(log_frame, height=7, wrap=tk.WORD, font=("Consolas", 9))
        self.log_text.pack(fill=tk.BOTH, expand=True)

        # 按钮区
        btn_frame = ttk.Frame(main_frame)
        btn_frame.pack(fill=tk.X, pady=(0, 0))
        self.parse_btn = ttk.Button(btn_frame, text="🔍 解析预览", command=self._parse_preview)
        self.parse_btn.pack(side=tk.LEFT, padx=(0, 10))
        self.start_btn = ttk.Button(btn_frame, text="▶️ 开始下载", command=self._start_download)
        self.start_btn.pack(side=tk.LEFT, padx=(0, 10))
        self.retry_btn = ttk.Button(btn_frame, text="🔄 重新下载失败文件", command=self._retry_failed)
        self.retry_btn.pack(side=tk.LEFT, padx=(0, 10))
        self.stop_btn = ttk.Button(btn_frame, text="⏹️ 停止", command=self._stop_download, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(btn_frame, text="💾 保存配置", command=self._save_config).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(btn_frame, text="📂 打开目录", command=self._open_dir).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(btn_frame, text="🗑️ 清空日志", command=lambda: self.log_text.delete(1.0, tk.END)).pack(side=tk.RIGHT)

    def _log(self, msg):
        def _append():
            self.log_text.insert(tk.END, msg + "\n")
            self.log_text.see(tk.END)
        self.root.after(0, _append)

    def _update_progress(self, current, total, msg=""):
        def _update():
            if total > 0:
                self.progress_bar['value'] = (current / total) * 100
            self.status_var.set(f"[{current}/{total}] {msg}" if msg else f"[{current}/{total}]")
        self.root.after(0, _update)

    def _paste_cookie(self):
        try:
            self.cookie_var.set(self.root.clipboard_get().strip())
            self._log("✅ 已从剪贴板粘贴Cookie")
        except Exception:
            self._log("❌ 剪贴板为空或无法读取")

    def _browse_dir(self):
        directory = filedialog.askdirectory(title="选择保存目录")
        if directory:
            self.output_dir_var.set(directory)

    def _open_dir(self):
        dir_path = os.path.abspath(self.output_dir_var.get().strip() or "./downloads")
        os.makedirs(dir_path, exist_ok=True)
        if sys.platform == 'win32':
            os.startfile(dir_path)
        elif sys.platform == 'darwin':
            os.system(f'open "{dir_path}"')
        else:
            os.system(f'xdg-open "{dir_path}" 2>/dev/null')

    def _get_config(self):
        return {
            'doc_url': self.doc_url_var.get().strip(),
            'api_token': self.api_token_var.get().strip(),
            'cookie': self.cookie_var.get().strip(),
            'output_dir': self.output_dir_var.get().strip(),
            'zip_filename': self.zip_name_var.get().strip(),
            'file_types': self.file_types_var.get().strip(),
            'create_zip': self.create_zip_var.get(),
            'skip_existing': self.skip_existing_var.get(),
            'naming_template': self.naming_var.get().strip(),
            'doc_default_title': self.doc_default_var.get().strip(),
            'cat_default_title': self.cat_default_var.get().strip(),
            'sec_default_title': self.sec_default_var.get().strip(),
        }

    def _parse_preview(self):
        config = self._get_config()
        if not config['doc_url']:
            messagebox.showwarning("提示", "请填写语雀文档URL")
            return
        if not config['api_token']:
            messagebox.showwarning("提示", "请填写API Token")
            return

        self.parse_btn.config(state=tk.DISABLED)
        self.start_btn.config(state=tk.DISABLED)
        self.retry_btn.config(state=tk.DISABLED)
        self.progress_bar['value'] = 0
        self.downloader = YuqueDownloader(config=config, log_callback=self._log, progress_callback=self._update_progress)

        def task():
            try:
                self.downloader.parse_only()
            except Exception as e:
                self._log(f"\n❌ 解析出错: {str(e)}")
            finally:
                self.root.after(0, lambda: self._parse_finished())
        threading.Thread(target=task, daemon=True).start()

    def _parse_finished(self):
        self.parse_btn.config(state=tk.NORMAL)
        self.start_btn.config(state=tk.NORMAL)
        self.retry_btn.config(state=tk.NORMAL)

    def _start_download(self):
        if not self.downloader or not self.downloader.parsed_files:
            messagebox.showwarning("提示", "请先点击【解析预览】获取文件列表")
            return

        config = self._get_config()
        if not config['cookie']:
            messagebox.showwarning("提示", "请填写Cookie\n获取方式：访问https://www.yuque.com/api/mine → F12 → Network → 复制Cookie")
            return

        self.downloader.config = config
        self.parse_btn.config(state=tk.DISABLED)
        self.start_btn.config(state=tk.DISABLED)
        self.retry_btn.config(state=tk.DISABLED)
        self.stop_btn.config(state=tk.NORMAL)

        def task():
            try:
                self.downloader.run_download()
            except Exception as e:
                self._log(f"\n❌ 下载出错: {str(e)}")
            finally:
                self.root.after(0, self._download_finished)
        threading.Thread(target=task, daemon=True).start()

    def _retry_failed(self):
        config = self._get_config()
        if not config['cookie']:
            messagebox.showwarning("提示", "请填写Cookie后重试")
            return

        if not self.downloader:
            self.downloader = YuqueDownloader(config=config, log_callback=self._log, progress_callback=self._update_progress)
        else:
            self.downloader.config = config
        self.downloader._stop_flag = False

        self.parse_btn.config(state=tk.DISABLED)
        self.start_btn.config(state=tk.DISABLED)
        self.retry_btn.config(state=tk.DISABLED)
        self.stop_btn.config(state=tk.NORMAL)

        def task():
            try:
                self.downloader.retry_failed_files()
            except Exception as e:
                self._log(f"\n❌ 重试出错: {str(e)}")
            finally:
                self.root.after(0, self._download_finished)
        threading.Thread(target=task, daemon=True).start()

    def _stop_download(self):
        if self.downloader:
            self.downloader.stop()
            self._log("⚠️ 正在停止下载...")

    def _download_finished(self):
        self.parse_btn.config(state=tk.NORMAL)
        self.start_btn.config(state=tk.NORMAL)
        self.retry_btn.config(state=tk.NORMAL)
        self.stop_btn.config(state=tk.DISABLED)

    def _save_config(self):
        config = self._get_config()
        save_data = {k: v for k, v in config.items() if k != 'cookie'}
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
        try:
            with open(config_path, 'w', encoding='utf-8') as f:
                json.dump(save_data, f, ensure_ascii=False, indent=2)
            self._log(f"✅ 配置已保存到: {config_path}")
        except Exception as e:
            self._log(f"❌ 保存配置失败: {str(e)}")

    def _load_config(self):
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
        if not os.path.exists(config_path):
            return
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                config = json.load(f)
            if config.get('doc_url'): self.doc_url_var.set(config['doc_url'])
            if config.get('api_token'): self.api_token_var.set(config['api_token'])
            if config.get('output_dir'): self.output_dir_var.set(config['output_dir'])
            if config.get('zip_filename'): self.zip_name_var.set(config['zip_filename'])
            if config.get('file_types'): self.file_types_var.set(config['file_types'])
            if config.get('naming_template'): self.naming_var.set(config['naming_template'])
            if config.get('doc_default_title'): self.doc_default_var.set(config['doc_default_title'])
            if config.get('cat_default_title'): self.cat_default_var.set(config['cat_default_title'])
            if config.get('sec_default_title'): self.sec_default_var.set(config['sec_default_title'])
            if 'create_zip' in config: self.create_zip_var.set(config['create_zip'])
            if 'skip_existing' in config: self.skip_existing_var.set(config['skip_existing'])
            self._log("✅ 已加载保存的配置")
        except Exception as e:
            self._log(f"⚠️ 加载配置失败: {str(e)}")

    def run(self):
        self.root.mainloop()


def run_cli():
    """命令行启动入口"""
    import argparse
    parser = argparse.ArgumentParser(description=f'语雀文档附件下载器 v{VERSION}')
    parser.add_argument('--url', help='语雀文档URL')
    parser.add_argument('--token', help='语雀API Token')
    parser.add_argument('--cookie', help='浏览器Cookie')
    parser.add_argument('--output', '-o', default='./downloads', help='保存目录')
    parser.add_argument('--zip', help='ZIP文件名')
    parser.add_argument('--types', help='文件类型过滤')
    parser.add_argument('--no-zip', action='store_true', help='不创建ZIP')
    parser.add_argument('--no-skip', action='store_true', help='不跳过已下载文件')
    parser.add_argument('--parse-only', action='store_true', help='仅解析不下载')
    parser.add_argument('--retry-failed', action='store_true', help='重试失败文件')
    args = parser.parse_args()

    config = DEFAULT_CONFIG.copy()
    if args.url: config['doc_url'] = args.url
    if args.token: config['api_token'] = args.token
    if args.cookie: config['cookie'] = args.cookie
    if args.output: config['output_dir'] = args.output
    if args.zip: config['zip_filename'] = args.zip
    if args.types: config['file_types'] = args.types
    if args.no_zip: config['create_zip'] = False
    if args.no_skip: config['skip_existing'] = False

    downloader = YuqueDownloader(config=config)
    
    if args.retry_failed:
        downloader.retry_failed_files()
    elif args.parse_only:
        downloader.parse_only()
    else:
        downloader.parse_only()
        downloader.run_download()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        run_cli()
    else:
        app = YuqueDownloaderGUI()
        app.run()
