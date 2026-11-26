CREATE TABLE items (id serial PRIMARY KEY, name text NOT NULL);
CREATE INDEX items_name_trgm ON items USING gin (name gin_trgm_ops);
