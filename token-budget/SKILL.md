---
name: token-budget
description: ดูและจัดการงบ token รายสัปดาห์ของ Claude Code (สถานะ, โควต้าวันนี้, override ระดับ model). Use when the user asks about weekly usage, token quota, budget tier, or wants to override the automatic cheaper-model switch.
argument-hint: "[status | override 2h | override off]"
model: haiku
allowed-tools: Bash(python3 *budget.py*)
---

# token-budget

ระบบนี้ทำงานอัตโนมัติผ่าน statusLine และ hooks (ติดตั้งด้วย `install.sh`). Skill นี้ใช้ดูสถานะและสั่งงานด้วยมือ

## เมื่อถูกเรียก

รันคำสั่งตาม argument แล้วแสดงผลลัพธ์ให้ผู้ใช้ตามที่พิมพ์ออกมา (ภาษาไทย) โดยไม่ต้องอธิบายเพิ่มยาว ๆ:

- ไม่มี argument หรือ `status` → `python3 ~/.claude/skills/token-budget/scripts/budget.py status`
- `override <เวลา>` เช่น `override 2h`, `override 90m` → `python3 ~/.claude/skills/token-budget/scripts/budget.py override <เวลา>`
- `override off` → `python3 ~/.claude/skills/token-budget/scripts/budget.py override off`

หลัง override บอกผู้ใช้ว่า model ของ session ที่เปิดอยู่จะไม่เปลี่ยนเอง ให้พิมพ์ `/model opus` หากต้องการใช้ทันที

## กติกาการเลือก model (ใช้เสมอเมื่อ hook แจ้ง tier)

| ระดับ | เงื่อนไข | หลัก | subagent |
|---|---|---|---|
| 🟢 ปกติ | ต่ำกว่า 50% และไม่เร็วกว่าแผน | opus | sonnet |
| 🟡 ประหยัด | ถึง 50% หรือเร็วกว่าแผน >10 จุด | sonnet | haiku |
| 🟠 เข้มงวด | ถึง 75%, เร็วกว่าแผน >20 จุด หรือเกินโควต้าวันนี้ | sonnet | haiku |
| 🔴 วิกฤต | ถึง 90% หรือเหลือน้อยกว่าโควต้าสำรองวันพฤหัส | haiku | haiku |

วิธีประหยัด: ใช้ haiku กับงานค้นหา/สรุป, อ่านไฟล์เฉพาะช่วงที่ต้องใช้, ไม่รัน subagent พร้อมกันหลายตัวในระดับ 🟠 ขึ้นไป, แนะนำ `/compact` เมื่อ context ยาว
