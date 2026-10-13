#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自定义余量脚本（第三方数据源）：DeepSeek（数据来源=电脑B「AI 额度控制台」192.168.5.35:8766 第三方聚合服务，非平台官方直查）
====================================================
平台即文件名，无需 provider 参数；可选参数串（name:value;）见 _console_common.py 模块注释：
  url:/mode:auto|result|refresh/token:/timeout:
执行器契约见 app/core/quota_providers.py::_run_custom_script。
"""
import sys

import _console_common as cc

if __name__ == "__main__":
    sys.exit(cc.main("deepseek"))
