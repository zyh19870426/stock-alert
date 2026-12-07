#!/usr/bin/env node
/* 存档体积裁剪（2026-12-07）
 * ==================
 * flow-history.json 一旦越过 GitHub contents API 的单文件 1MB 硬上限，该 API 只回
 * 931 字节空壳（实测），页面「权威源」整条失效，只剩 jsDelivr 单源 → CDN 一抖动就整页
 * 「加载失败（云端存档不可用）」。
 *
 * 平时由 flow-daily.js 写盘时的 capSize 守卫自动守住；本脚本用于**立刻把已超限的
 * 存量文件压下来**（不必等下一次 run），也便于本地复核。
 *
 * 用法：
 *   node flow-trim.js            # 就地裁剪到 900KB
 *   node flow-trim.js --dry      # 只报告，不写
 *   node flow-trim.js --max=850  # 指定上限 KB
 */
'use strict'
const fs = require('fs')
const path = require('path')
const { capSize } = require('./flow-daily.js')

const DIR = process.env.FLOW_DIR || __dirname
const FILE = path.join(DIR, 'flow-history.json')
const DRY = process.argv.includes('--dry')
const maxArg = process.argv.filter(a => /^--max=/.test(a)).map(a => Number(a.split('=')[1]))[0]
const MAX_BYTES = (maxArg || 900) * 1024

const hist = JSON.parse(fs.readFileSync(FILE, 'utf8'))
const before = Buffer.byteLength(JSON.stringify(hist))
const beforeDays = hist.days.length          /* ★ 必须在 capSize 之前取：它会就地 shift */
const capped = capSize(hist, MAX_BYTES, 5)
console.log('裁剪前 ' + Math.round(before / 1024) + 'KB（' + beforeDays + ' 天）')
console.log('裁剪后 ' + Math.round(capped.bytes / 1024) + 'KB（' + hist.days.length + ' 天，丢 ' +
  capped.trimmed + ' 天）')
console.log('limits: contents API 1MB / 本次上限 ' + Math.round(MAX_BYTES / 1024) + 'KB / 余量 ' +
  Math.round((1048576 - capped.bytes) / 1024) + 'KB')
if (DRY) { console.log('[dry] 未写盘'); process.exit(0) }
if (!capped.trimmed) { console.log('无需裁剪'); process.exit(0) }
fs.writeFileSync(FILE, capped.body)
console.log('已写回 ' + FILE)
