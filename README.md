# AI Fund Monitor (Crypto Fund Monitoring & Prediction)

Real-time crypto fund watcher that:
- scans market candidates,
- creates a pending fund,
- removes weak coins during a delay window,
- detects “bottoming out” confirmation,
- promotes to LIVE fund,
- tracks profit/loss thresholds and sells automatically,
- sends updates to a PHP dashboard endpoint,
- includes a Tkinter GUI button to force-promote.

## How it works
1) Scan Market → select strong candidates  
2) Pending Fund → observe + clean weak coins  
3) Bottom Confirmation → promote to LIVE  
4) Live Fund → auto-sell (profit/loss/manual)

## Install
```bash
pip install -r requirements.txt

## Disclaimer
This project is for research and educational purposes only.
It does NOT execute real trades and is NOT financial advice.

## Architecture
Market Scan → Pending Fund → Cleaning Phase → Bottom Confirmation → Live Fund → Auto-Sell
