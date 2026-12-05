-- Apply once to existing metastores after preserve_guild_spec_definitions.sql.
--
-- last_error holds the last launch failure (an AgentLaunchFailure as JSON) of an agent, and the
-- failure that put a guild in ERROR. The metastore also adds these columns itself when it opens a
-- database that lacks them (Metastore.add_missing_columns); this file is for databases managed by hand.
ALTER TABLE guilds ADD COLUMN last_error JSON;
ALTER TABLE agents ADD COLUMN last_error JSON;

-- Guild managers no longer carry a copy of the guild spec in their properties. Each manager removes
-- the copy from its own row when it starts; to clean every row at once instead:
--
-- PostgreSQL:
--   UPDATE agents
--      SET properties = (properties::jsonb - 'guild_spec')::json,
--          spec_data  = jsonb_set(spec_data::jsonb, '{properties}',
--                                 (spec_data::jsonb -> 'properties') - 'guild_spec')::json
--    WHERE id LIKE '%#manager_agent';
--
-- SQLite:
--   UPDATE agents
--      SET properties = json_remove(properties, '$.guild_spec'),
--          spec_data  = json_remove(spec_data, '$.properties.guild_spec')
--    WHERE id LIKE '%#manager_agent';
