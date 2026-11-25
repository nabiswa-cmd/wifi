#!/usr/bin/env python3
"""
Run this as a separate persistent process alongside the Gunicorn web
service on the VPS. It uses the same codebase and DATABASE_URL.

Loops forever, calling the management commands on an interval:
  - expire_subscriptions  (every EXPIRY_INTERVAL_SECONDS)
  - process_platform_subscriptions (every PLATFORM_BILLING_INTERVAL_SECONDS)
  - process_customer_payments (every CUSTOMER_PAYMENT_INTERVAL_SECONDS)
  - sync_mikrotik         (every SYNC_INTERVAL_SECONDS)
  - process_sms           (every SMS_INTERVAL_SECONDS, default 15)
  - purge_tenant_signup_verifications (every SIGNUP_CLEANUP_INTERVAL_SECONDS)
"""
import os
import time

import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()

from django.core.management import call_command  # noqa: E402

EXPIRY_INTERVAL_SECONDS = int(os.environ.get('EXPIRY_INTERVAL_SECONDS', '60'))
SYNC_INTERVAL_SECONDS = int(os.environ.get('SYNC_INTERVAL_SECONDS', '30'))
SIGNUP_CLEANUP_INTERVAL_SECONDS = int(os.environ.get('SIGNUP_CLEANUP_INTERVAL_SECONDS', '3600'))
PLATFORM_BILLING_INTERVAL_SECONDS = int(os.environ.get('PLATFORM_BILLING_INTERVAL_SECONDS', '60'))
CUSTOMER_PAYMENT_INTERVAL_SECONDS = int(os.environ.get('CUSTOMER_PAYMENT_INTERVAL_SECONDS', '10'))

SMS_INTERVAL_SECONDS = int(os.environ.get('SMS_INTERVAL_SECONDS', '15'))


def main():
    last_expiry = 0.0
    last_platform_billing = 0.0
    last_customer_payments = 0.0
    last_sync = 0.0
    last_signup_cleanup = 0.0
    last_sms = 0.0
    print('Worker started.', flush=True)
    while True:
        now = time.monotonic()
        if now - last_expiry >= EXPIRY_INTERVAL_SECONDS:
            try:
                call_command('expire_subscriptions')
            except Exception as exc:  # noqa: BLE001 - keep the loop alive no matter what
                print(f'expire_subscriptions failed: {exc}', flush=True)
            last_expiry = now

        if now - last_platform_billing >= PLATFORM_BILLING_INTERVAL_SECONDS:
            try:
                call_command('process_platform_subscriptions')
            except Exception as exc:  # noqa: BLE001
                print(f'process_platform_subscriptions failed: {exc}', flush=True)
            last_platform_billing = now

        if now - last_customer_payments >= CUSTOMER_PAYMENT_INTERVAL_SECONDS:
            try:
                call_command('process_customer_payments')
            except Exception as exc:  # noqa: BLE001
                print(f'process_customer_payments failed: {exc}', flush=True)
            last_customer_payments = now

        if now - last_sync >= SYNC_INTERVAL_SECONDS:
            try:
                call_command('sync_mikrotik')
            except Exception as exc:  # noqa: BLE001
                print(f'sync_mikrotik failed: {exc}', flush=True)
            last_sync = now

        if now - last_signup_cleanup >= SIGNUP_CLEANUP_INTERVAL_SECONDS:
            try:
                call_command('purge_tenant_signup_verifications')
            except Exception as exc:  # noqa: BLE001
                print(f'purge_tenant_signup_verifications failed: {exc}', flush=True)
            last_signup_cleanup = now

        if now - last_sms >= SMS_INTERVAL_SECONDS:
            try:
                call_command('process_sms')
            except Exception as exc:  # noqa: BLE001
                print(f'process_sms failed: {exc}', flush=True)
            last_sms = now

        time.sleep(5)


if __name__ == '__main__':
    main()
