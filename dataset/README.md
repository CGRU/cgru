# 图像实验样本

本目录中的 PNG 可直接上传。第三方图片按各来源的使用说明提供。

- kodim01.png 至 kodim24.png 来自 [Kodak Lossless True Color Image Suite](https://r0k.us/graphics/kodak/)，保留原始 PNG。每张对应 96 个 64×64 图块。
- sipi-4.1.07.png 和 sipi-4.1.08.png 来自 [USC-SIPI Miscellaneous](https://sipi.usc.edu/database/database.php?volume=misc)，由原始 TIFF 转存为 RGB PNG。USC 将这两张糖豆照片列为可自由使用。见[来源说明](https://sipi.usc.edu/database/copyright.php)。
- 大图压力测试可从 [DIV2K 官方验证集](https://data.vision.ee.ethz.ch/cvl/DIV2K/DIV2K_valid_HR.zip) 解压 0801.png 和 0802.png 到本目录。官方限定学术研究用途，图片版权归原作者。见[数据集说明及论文引用](https://data.vision.ee.ethz.ch/cvl/DIV2K/)。

## 性能测试样本

共 94 张 PNG。每张各提交一次时，按 64×64 分块会产生 13,792 个任务。index.csv 列出每张图的尺寸、图块数和文件大小。新增的 USC-SIPI 样本包括 37 张航拍图（2.1、2.2、3.2 系列）、19 张纹理图（1.4、1.5 系列）、10 帧 motion 序列，以及 gray21.512 和 ruler.512 两张测试图。文件名保留原图编号，原始 TIFF 转存为 RGB PNG。各卷及使用说明见 [USC-SIPI](https://sipi.usc.edu/database/)。

测吞吐时将 IMAGE_LAB_DEMO_DELAY_MS 设为 0，固定提交顺序与工作进程数。分别记录每秒完成图块数、作业排队时间及端到端耗时。默认 64 MiB 运行镜像适合小批测试，全量运行前请准备独立的大容量镜像。
