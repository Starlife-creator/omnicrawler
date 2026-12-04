OmniCrawler Windows 便携版
=========================

1. 请完整解压整个 OmniCrawler 文件夹，建议放到 D:\OmniCrawler。
2. 双击“OmniCrawler.exe”即可启动，无需安装 Python 或浏览器。
   若没有窗口出现（例如 exe 被杀软首次扫描拦下，或文件缺失），再双击
   “OmniCrawler-Launcher.bat”：它会给出中文报错，并等待最长 60 秒。
3. 在第一步填写任务名称、业务目标和浏览器地址栏中的入口网址。
   如果翻页时地址栏不变，请点击“学习点击/搜索/翻页”，不要猜 URL。
4. 建议先点击“试跑检查”，确认少量样本正确后再正式运行。
5. 配置、日志、断点和结果默认保存在当前应用文件夹中。

请勿单独复制 OmniCrawler.exe 或 omnicrawler.exe。动态网页运行依赖同目录的
browsers 文件夹，帮助依赖 docs 文件夹。

本包自包含 GUI、CLI、Python、HTTP/HTML、Playwright Chromium、PDF 原生文本、
Excel、异步请求和系统凭据接口，适合大多数网页/API/PDF 文本任务。

★ **2026-12-04 起不再区分 Standard / Full 两个版本。** 本包只含轻量纯 Python
依赖（共 21 项），不含重依赖 —— 这是体积能控制在 500 MB 左右的原因
（其余是 Chromium）。需要哪一块就按需装组件：

    omnicrawler components install ocr-paddle          # PaddleOCR（约 515 MB）
    omnicrawler components install tesseract-chi-sim    # Tesseract 中文语言包

其余重依赖（Selenium、Scrapy、Parquet/DuckDB、Redis、PostgreSQL、OpenSearch、S3）
属于源码安装的 extras，不随便携包发放：

    pip install omnicrawler[selenium]      # Selenium / ChromeDriver
    pip install omnicrawler[scrapy]        # Scrapy
    pip install omnicrawler[storage]       # S3 / DuckDB / Parquet
    pip install omnicrawler[postgresql]    # PostgreSQL
    pip install omnicrawler[search]        # OpenSearch
    pip install omnicrawler[distributed]   # Redis

★ 本地采集不依赖上述任何一项。
