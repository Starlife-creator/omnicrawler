# RapidOCR / ONNX Runtime

RapidOCR 库及其随包 ONNX 模型。本配方声明 Windows/Linux，不据此声明 macOS。

**能力声明：** `ocr.rapidocr`。**配方平台：** Windows x86_64；Linux x86_64 / aarch64（CPython 3.13）。不提供 Windows ARM64 或 macOS；声明支持不等于原生实跑。

## 用法与边界

本轮 Linux x86-64 / CPython 3.13 在离线样本图片上识别出 OMNI 42（去空白比较）；这不代表所有图片、架构及操作系统都已验证。Windows 是否可装取决于当前 ABI 和对应 wheel，需在目标平台检验。不承诺 macOS 或精度高于/低于其他 OCR 引擎。

当前组件是 wheel-pack，不是文档工作台可租用的已签名原生 .ocp 引擎。语言数据也须由兼容的实际引擎消费。

## 项目使用

在项目对应的市场入口安装，以项目根目录的 components 回执为准；不要将别处的同名目录视为这个项目的安装。安装、库加载、业务样例与上层工作流是不同的检查。
