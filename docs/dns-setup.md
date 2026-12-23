# DNS Setup Guide

Mox handles both email deliverability and automatic Let's Encrypt HTTPS certificates, so accurate DNS records are essential.

## 1. Core A Records

Create these records pointing to your VPS public IPv4 address:

| Type | Name | Value | Cloudflare Proxy |
| --- | --- | --- | --- |
| `A` | `mail` (`mail.example.com`) | `<SERVER_IP>` | **DNS only** (grey cloud) |
| `A` | `srv1` (`srv1.example.com`) | `<SERVER_IP>` | **DNS only** recommended for ACME TLS |
| `A` | *(each website domain)* | `<SERVER_IP>` | **DNS only** recommended for auto HTTPS |

> **Why DNS-only?** Cloudflare's orange cloud proxy breaks SMTP/IMAP traffic (`25`, `465`, `993`) and can interfere with Mox's direct Let's Encrypt certificate checks.

## 2. Reverse DNS (PTR)

In your **VPS provider's control panel** (not your domain DNS provider), set the server's reverse DNS (PTR) record to match your mail hostname:

```text
<SERVER_IP>  ->  mail.example.com
```

Without a matching PTR record, major mail providers (Gmail, Outlook, etc.) will frequently reject or spam-folder outbound email.

## 3. Mail Authentication Records

Generate the exact `MX`, `SPF`, `DKIM`, `DMARC`, `MTA-STS`, `TLSRPT`, and `SRV` records Mox expects:

```bash
/home/mox/mox config dnsrecords example.com
```

Add all printed records to your DNS zone. You can also view them from **ShivPanel → Mail (Mox) → DNS**.

## 4. Verify DNS & Deliverability

Wait for DNS propagation, then run:

```bash
/home/mox/mox config dnscheck example.com
```

Or click **DNS** next to the domain in ShivPanel to inspect both required records and live check results.

## 5. Outbound Port 25 Blocked?

Some cloud VPS providers block outbound TCP port `25` on new accounts. If installation fails during `mox quickstart`, re-run with:

```bash
sudo bash install.sh --skip-dial
```

(or set `SKIP_MOX_DIAL="yes"` in `config.env`). Ask your VPS provider to unblock port `25` before sending outbound mail directly.
