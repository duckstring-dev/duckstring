-- The secrets a Pond reads ([pond] secrets), as a JSON list of names: resolved on the Catchment at each Run and
-- handed to its Duck's environment (or an App instance's). Never values.
ALTER TABLE pond_version ADD COLUMN secrets TEXT;
