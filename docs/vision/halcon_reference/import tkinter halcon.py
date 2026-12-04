import tkinter as tk
from tkinter import filedialog, scrolledtext, messagebox
import requests
import json
import cv2
import numpy as np
import os
import threading
import subprocess
import time
from PIL import Image, ImageTk

# ================= 配置区 =================
API_URL = "http://127.0.0.1:5000/api/match"
# =========================================

class HalconAllInOneApp:
    def __init__(self, root):
        self.root = root
        self.root.title("HALCON 一体化客户端")
        self.root.geometry("1000x800")
        self.root.resizable(False, False) # 固定窗口大小
        
        # 绑定窗口关闭事件，确保退出时杀掉 C# 进程
        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)
        
        self.csharp_process = None
        self.current_image_path = ""
        self.tk_image = None  # 防止被垃圾回收

        self._build_ui()

    def _build_ui(self):
        # ---------- 1. 服务控制区 ----------
        frame_srv = tk.LabelFrame(self.root, text="1. C# HTTP 服务控制", padx=10, pady=5)
        frame_srv.pack(fill=tk.X, padx=10, pady=5)

        self.srv_path_var = tk.StringVar(value="未启动服务")
        tk.Label(frame_srv, textvariable=self.srv_path_var, fg="gray", anchor="w").pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.btn_start_srv = tk.Button(frame_srv, text="选择服务 Exe 并启动", command=self.start_csharp_service)
        self.btn_start_srv.pack(side=tk.RIGHT)

        # ---------- 2. 图片操作区 ----------
        frame_img_ctrl = tk.LabelFrame(self.root, text="2. 图像处理", padx=10, pady=5)
        frame_img_ctrl.pack(fill=tk.X, padx=10, pady=5)

        self.img_path_var = tk.StringVar(value="未选择图片")
        tk.Label(frame_img_ctrl, textvariable=self.img_path_var, fg="blue", anchor="w").pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.btn_select_img = tk.Button(frame_img_ctrl, text="📁 选择图片", command=self.select_image, state=tk.DISABLED)
        self.btn_select_img.pack(side=tk.RIGHT, padx=(5, 0))

        self.btn_run = tk.Button(frame_img_ctrl, text="🚀 开始识别", command=self.start_match_thread, bg="#4CAF50", fg="white", state=tk.DISABLED)
        self.btn_run.pack(side=tk.RIGHT)

        # ---------- 3. 图像显示区 (固定大小 960x500 左右) ----------
        frame_display = tk.Frame(self.root, bg="#e0e0e0", width=960, height=500)
        frame_display.pack(padx=10, pady=5)
        frame_display.pack_propagate(False) # 强制保持大小

        self.image_label = tk.Label(frame_display, text="图像显示区域", bg="#e0e0e0")
        self.image_label.pack(fill=tk.BOTH, expand=True)

        # ---------- 4. 日志输出区 ----------
        frame_log = tk.LabelFrame(self.root, text="3. 运行日志", padx=5, pady=5)
        frame_log.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

        self.log_text = scrolledtext.ScrolledText(frame_log, bg="#f4f4f4", font=("Consolas", 10), height=8)
        self.log_text.pack(fill=tk.BOTH, expand=True)
        self.log("欢迎使用！请先选择并启动 C# HTTP 服务。")

    def log(self, message):
        """追加日志"""
        self.log_text.insert(tk.END, message + "\n")
        self.log_text.see(tk.END)

    # ================= 服务控制逻辑 =================
    def start_csharp_service(self):
        exe_path = filedialog.askopenfilename(
            title="选择 C# HTTP 服务 EXE",
            filetypes=[("可执行文件", "*.exe")]
        )
        if not exe_path:
            return

        self.srv_path_var.set(f"正在启动: {os.path.basename(exe_path)}...")
        self.btn_start_srv.config(state=tk.DISABLED)
        self.log(f"正在拉起 C# 服务: {exe_path}")

        try:
            # 隐藏黑框启动 C# 进程
            creation_flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            self.csharp_process = subprocess.Popen([exe_path], creationflags=creation_flags)
            
            # 开启子线程轮询端口
            threading.Thread(target=self._wait_for_service, daemon=True).start()
        except Exception as e:
            self.log(f"❌ 启动服务失败: {e}")
            self.btn_start_srv.config(state=tk.NORMAL)

    def _wait_for_service(self):
        """等待 HTTP 服务就绪"""
        for _ in range(15): # 最多等 7.5 秒
            try:
                requests.get("http://127.0.0.1:5000/", timeout=1)
                self.root.after(0, self._on_service_ready)
                return
            except requests.ConnectionError:
                time.sleep(0.5)
        
        self.root.after(0, lambda: self.log("❌ 服务启动超时，请检查 C# 端是否有报错。"))
        self.root.after(0, lambda: self.btn_start_srv.config(state=tk.NORMAL))

    def _on_service_ready(self):
        self.srv_path_var.set("✅ C# 服务已就绪 (监听端口 5000)")
        self.log("✅ C# HTTP 服务启动成功！")
        self.btn_select_img.config(state=tk.NORMAL)
        self.btn_start_srv.config(text="重新启动服务", state=tk.NORMAL)

    def on_closing(self):
        """退出时清理子进程"""
        if self.csharp_process:
            self.csharp_process.terminate()
            self.csharp_process.wait(timeout=2)
        self.root.destroy()

    # ================= 业务逻辑 =================
    def select_image(self):
        file_path = filedialog.askopenfilename(
            title="选择测试图片",
            filetypes=[("图像文件", "*.png *.jpg *.jpeg *.bmp *.tif *.tiff"), ("所有文件", "*.*")]
        )
        if file_path:
            self.current_image_path = file_path
            self.img_path_var.set(file_path)
            self.btn_run.config(state=tk.NORMAL)
            self.log(f"已加载图片: {file_path}")
            
            # 预览原图
            self._display_image(file_path, None)

    def start_match_thread(self):
        if not self.current_image_path:
            return
        
        self.btn_run.config(state=tk.DISABLED, text="⏳ 识别中...")
        self.log("-" * 50)
        self.log("正在请求 HTTP API 进行识别...")
        
        threading.Thread(target=self._call_api, daemon=True).start()

    def _call_api(self):
        payload = {"ImagePath": self.current_image_path}
        try:
            response = requests.post(API_URL, json=payload, timeout=15)
            response.raise_for_status()
            result = response.json()
            
            if result.get("Success"):
                matches = result.get("Results", [])
                self.root.after(0, lambda: self.log(f"✅ 匹配成功！找到 {len(matches)} 个目标"))
                
                for i, m in enumerate(matches):
                    self.root.after(0, lambda m=m, i=i: self.log(
                        f"  目标 {i+1}: 行={m['Row']:.1f}, 列={m['Column']:.1f}, 角度={m['Angle']:.2f}, 分数={m['Score']:.2f}"
                    ))
                
                # 在后台线程用 OpenCV 画图
                pil_img = self._draw_results(self.current_image_path, matches)
                if pil_img:
                    # 切回主线程更新 UI
                    self.root.after(0, lambda: self._update_ui_image(pil_img))
            else:
                self.root.after(0, lambda: self.log(f"❌ 算法执行失败: {result.get('Message')}"))
                
        except requests.exceptions.RequestException as e:
            self.root.after(0, lambda: self.log(f"❌ HTTP 请求失败: {e}"))
        finally:
            self.root.after(0, lambda: self.btn_run.config(state=tk.NORMAL, text="🚀 开始识别"))

    # ================= 图像绘制与显示 =================
    def _draw_results(self, image_path, matches):
        """在后台线程执行 OpenCV 画图并返回 PIL 图像"""
        try:
            # 兼容中文路径读取
            img_data = np.fromfile(image_path, dtype=np.uint8)
            img = cv2.imdecode(img_data, cv2.IMREAD_COLOR)
            if img is None:
                return None

            for res in matches:
                row = int(res['Row'])
                col = int(res['Column'])
                angle = res['Angle']
                score = res['Score']
                
                # 画十字中心
                cv2.drawMarker(img, (col, row), (0, 255, 0), cv2.MARKER_CROSS, 40, 2)
                # 画圆
                radius = int(100 * res['ScaleRow']) 
                cv2.circle(img, (col, row), radius, (0, 255, 0), 2)
                # 画角度指示线
                end_x = int(col + radius * np.cos(angle))
                end_y = int(row + radius * np.sin(angle))
                cv2.line(img, (col, row), (end_x, end_y), (255, 0, 0), 2)
                # 写分数
                text = f"Score: {score:.2f}"
                cv2.putText(img, text, (col + 10, row - 10), 
                            cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 255), 2)

            # OpenCV BGR -> RGB PIL
            img_rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
            return Image.fromarray(img_rgb)
        except Exception as e:
            self.root.after(0, lambda: self.log(f"⚠️ 绘图失败: {e}"))
            return None

    def _display_image(self, image_path, matches):
        """主线程调用：仅用于显示原图预览"""
        pil_img = self._draw_results(image_path, matches or [])
        if pil_img:
            self._update_ui_image(pil_img)

    def _update_ui_image(self, pil_img):
        """主线程调用：将 PIL 图像适配到固定大小并显示"""
        # 固定显示区域大概为 960x500，等比缩放
        pil_img.thumbnail((960, 500), Image.LANCZOS)
        
        # 必须赋值给 self.tk_image 防止被 GC 回收
        self.tk_image = ImageTk.PhotoImage(pil_img)
        self.image_label.config(image=self.tk_image, text="")

if __name__ == "__main__":
    root = tk.Tk()
    app = HalconAllInOneApp(root)
    root.mainloop()