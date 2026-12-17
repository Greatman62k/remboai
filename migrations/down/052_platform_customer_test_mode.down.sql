-- Roll back 052_platform_customer_test_mode.sql.
DROP INDEX IF EXISTS platform_customer_test_one_open_per_admin;
DROP INDEX IF EXISTS platform_customer_test_salon_sender;
DROP TABLE IF EXISTS platform_customer_test_sessions;
