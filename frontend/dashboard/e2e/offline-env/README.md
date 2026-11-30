Intentionally holds no `.env` file. `vite.offline.config.ts` and `vitest.config.ts` use this directory as Vite's `envDir`, so local tests never read a
developer's `.env.local`. Do not add environment files here.
