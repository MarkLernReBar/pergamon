# Site assets

The library illustration is an original AI-assisted design for Pergamon. The mark, cover, social preview and site use the same ink, paper and orange palette.

The site serves the Latin variable fonts [Inter](https://github.com/rsms/inter) and [Newsreader](https://github.com/productiontype/Newsreader) locally. Each font retains its SIL Open Font License 1.1 and copyright notice in [inter-LICENSE.txt](inter-LICENSE.txt) and [newsreader-LICENSE.txt](newsreader-LICENSE.txt).

`providers.json` comes from the runtime registry and public test inputs. Regenerate it with `make catalog` at the repository root. The static page never sends an upstream request. Visitors copy a request and run it against their own instance.
