-- Demo fault for the local observability stack only; never apply this to a real database.
--
-- Inserting a product whose SKU starts with DEMO-FAIL- raises an error inside PostgreSQL.
-- The API doesn't expect that error, so the request fails with a 500. Its trace shows the
-- failing INSERT, and its log record carries the traceback. The demo traffic sends one such
-- request now and then, so the "Failed requests" panels have something to show.
--
-- Applied by the demo-faults service in compose.yml after every migration. It's safe to run
-- repeatedly. Other SKUs are not affected.

CREATE OR REPLACE FUNCTION demo_fail_marked_products() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.sku LIKE 'DEMO-FAIL-%' THEN
        RAISE EXCEPTION 'demo fault: inserts of % are made to fail', NEW.sku;
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER demo_fail_marked_products
    BEFORE INSERT ON products
    FOR EACH ROW EXECUTE FUNCTION demo_fail_marked_products();
