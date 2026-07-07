# Taobao Product Image Crawler

按关键词采集淘宝商品图片的小工具。脚本会读取关键词，搜索商品，保存商品主图、商家详情图，并把详情图按顺序拼成长图。

## 功能

- 按关键词搜索商品
- 每个关键词单独建目录
- 每个商品按真实商品 ID 建目录
- 保存商品主图和商家详情图
- 按顺序生成 `detail_merged.jpg`
- 生成 `metadata.csv`
- 过滤广告、无效商品、重复商品
- 过滤淘宝公共说明图，例如价格说明图
- 支持断点续跑
- 遇到风控、空结果时自动暂停或停止

## 环境

Python 3.12 已测试。

安装依赖：

```powershell
py -3.12 -m pip install requests pillow
```

## 准备文件

在脚本同目录准备两个文件：

```text
keywords.txt
cookies.txt
```

`keywords.txt` 每行一个关键词：

```text
笔记本电脑
路由器
充电宝
```

`cookies.txt` 放浏览器里复制出来的淘宝 Cookie，可以是下面这种格式：

```text
cookie1=xxx; cookie2=xxx; _m_h5_tk=xxx; ...
```

不要把 `cookies.txt` 提交到公开仓库。

## 输出结构

默认输出到 `output/`：

```text
output/
  关键词/
    metadata.csv
    商品ID/
      main/
        001.jpg
        002.jpg
      detail/
        001.jpg
        002.jpg
      detail_merged.jpg
```

`metadata.csv` 会记录商品 ID、标题、链接、图片数量、状态、错误原因和采集时间。

## 使用

跑单个关键词，取 10 个商品：

```powershell
py -3.12 -u taobao_crawler.py --keyword "笔记本电脑" --products-per-keyword 10 --output output_check --retry
```

从关键词文件读取，跑前 2 个关键词，每个关键词 10 个商品：

```powershell
py -3.12 -u taobao_crawler.py --keywords-file keywords.txt --keyword-start 0 --keyword-limit 2 --products-per-keyword 10 --output output_check --retry
```

全量跑：

```powershell
py -3.12 -u taobao_crawler.py --keywords-file keywords.txt --keyword-start 0 --keyword-limit 0 --products-per-keyword 100 --output output --retry
```

## 限速参数

淘宝风控比较敏感，不建议高速跑。下面是相对保守的参数：

```powershell
py -3.12 -u taobao_crawler.py --keywords-file keywords.txt --keyword-start 0 --keyword-limit 0 --products-per-keyword 100 --output output --retry --delay 8 --delay-jitter 8 --keyword-delay 120 --keyword-delay-jitter 180 --search-page-delay 15 --search-page-delay-jitter 15 --block-sleep 1800 --max-consecutive-blocks 1 --zero-result-sleep 600 --zero-result-retries 1 --max-consecutive-zero-results 3
```

常用参数：

```text
--delay                         每个商品后的基础等待秒数
--delay-jitter                  商品等待的随机追加秒数
--keyword-delay                 每个关键词后的基础等待秒数
--keyword-delay-jitter          关键词等待的随机追加秒数
--search-page-delay             搜索翻页之间的基础等待秒数
--search-page-delay-jitter      搜索翻页等待的随机追加秒数
--block-sleep                   触发 RGV/验证风控后的等待秒数
--max-consecutive-blocks        连续搜索风控多少次后停止
--zero-result-sleep             商品采集出现 main=0/detail=0 后等待多久再试
--zero-result-retries           main=0/detail=0 的重试次数
--max-consecutive-zero-results  连续 main=0/detail=0 多少次后停止
```

## 断点续跑

默认会跳过已经成功的商品。

如果要重试失败或部分成功的商品，加：

```powershell
--retry
```

## 图片过滤

脚本会过滤常见非商品图片：

- 广告跳转商品
- 无效商品 ID
- 重复商品
- 淘宝公共说明图
- 价格说明图，例如 URL 里带 `!!600000000`、`-tps-`，或 `<img>` 标签里有 `alt="价格说明"`

## 注意

这个脚本不负责登录，也不绕过人机验证。淘宝风控会受账号、网络、请求频率、浏览器环境等因素影响。大批量任务建议分批、低速跑，并准备可用账号和稳定网络环境。

