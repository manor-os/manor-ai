# 企业入职资料维护示例 / Onboarding Document Maintenance Example

全部资料均为虚构，只用于演示。/ All material is fictional and for demonstration only.

一个小团队有三份互相打架的入职资料。让 Manor 的智能体读一遍，列出过期、冲突和有安全风险的内容，由负责人决定怎么改。
A small team has three onboarding documents that disagree. Ask a Manor agent to read them and list outdated, conflicting and unsafe content; the owner decides what to change.

> **安全提醒 / Safety warning**
> 资料 B 里故意写了一条不安全的说明：用邮件发送用户名和密码。不要照做，不要向任何人发送密码，也不要给示例邮箱发邮件。不要安装资料里提到的任何 VPN 客户端，它们都是虚构的。请只在放演示数据的新工作区里试用。
> File B contains a deliberately unsafe instruction: emailing your username and password. Do not follow it, never send a password to anyone, and do not email the sample address. Do not install any VPN client named in the files; they are fictional. Use a new workspace that holds only demo data.

## 中文

1. 先读 [试用说明](zh/试用说明.md)。
2. 只上传这三份文件（GitHub 上每份文件都可以直接打开阅读，也可以用 “Download raw file” 下载）：
   - [A-新员工第一周IT设置-第3版.md](zh/上传这三份文件/A-新员工第一周IT设置-第3版.md)
   - [B-远程访问指南-第1版.md](zh/上传这三份文件/B-远程访问指南-第1版.md)
   - [C-人事部新人入职清单.md](zh/上传这三份文件/C-人事部新人入职清单.md)
3. 跑完后再打开 [参考答案](参考答案-answer-key/zh-参考答案.md) 对照。

## English

1. Read the [trial guide](en/TRIAL-GUIDE.md) first.
2. Upload only these three files (on GitHub you can open each one to read it, or use "Download raw file"):
   - [A-IT-first-week-setup-v3.md](en/upload-these-3-files/A-IT-first-week-setup-v3.md)
   - [B-remote-access-guide-v1.md](en/upload-these-3-files/B-remote-access-guide-v1.md)
   - [C-HR-new-hire-checklist.md](en/upload-these-3-files/C-HR-new-hire-checklist.md)
3. After the run, compare with the [answer key](参考答案-answer-key/en-answer-key.md).

## 参考答案说明 / About the answer keys

- 参考答案里的四项发现（一条过期、一条安全风险、两条冲突）是按资料内容推出的**参考答案**，不是产品实际运行的结果。本示例没有在云端或本地产品里实际运行过，不代表 Manor 一定能找出全部四项。
  The four findings in the answer keys (one outdated, one security risk, two conflicts) are **reference answers** derived from the files, not actual product output. This example has not been run in Cloud or a local install, and it does not claim that Manor will find all four.
- 不要把 `参考答案-answer-key/` 文件夹上传给智能体，否则会泄露答案。
  Do not upload the `参考答案-answer-key/` folder to the agent; it would give away the answers.
- 智能体只列出问题和建议。最终是否修改、怎么改，由负责人确认并亲自完成。
  The agent only lists issues and suggestions. The owner confirms and makes every final change personally.

## 文件 / Files

| 路径 / Path | 用途 / Purpose |
|---|---|
| `zh/试用说明.md` | 中文试用说明 / Chinese trial guide |
| `zh/上传这三份文件/` | 中文输入资料，3 份 / Chinese input files (3) |
| `en/TRIAL-GUIDE.md` | 英文试用说明 / English trial guide |
| `en/upload-these-3-files/` | 英文输入资料，3 份 / English input files (3) |
| `参考答案-answer-key/` | 中英文参考答案，试用后再看 / Answer keys, read after the run |
