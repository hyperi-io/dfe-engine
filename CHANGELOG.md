# Changelog

Rendered by CI and committed back at the end of a release -- do not edit by
hand. Release notes also appear on the GitHub Releases page, one per tag.

## [1.22.96](https://github.com/hyperi-io/dfe-engine/compare/v1.22.95...v1.22.96) (2026-12-22)

### What's Changed
* fix(ci): give the tests the org read token by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1339
* fix(transport): compile https push endpoints when direct hops run TLS by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1332
* fix(ci): grant id-token write for release signing by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1331
* fix(e2e): verify ClickHouse TLS against a private CA by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1334
* fix(yaml): key the parse cache on the file's bytes by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1328
* fix(deps): move dfe-engine to Python 3.15 by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1335
* fix(auth): sign the session cookie with SHA-384, 256-bit API keys by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1330
* fix(appmgmt): mark Kafka TLS trust keys as deployment-owned by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1336
* fix(check): run app release checks from the engine by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1329
* fix(tls): always verify certs, serve API over TLS by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1338
* fix(rules): fetch a rule's executions from rules v2 by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1341
* fix(services): reread saved service config even if mtime is unchanged by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1344
* fix(test): read a public contract without a stale token by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1342
* fix(test): stop the index tests reloading after a failed load by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1343
* fix(ci): run private-repo jobs on ARC and Namespace runners by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1345
* fix(cel): match scalo-rs filter tiers using grippo by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1347
* fix(deps): upgrade the engine lock to the latest releases by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1348
* fix(test): stop a hung test holding a CI job for hours by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1349
* fix(deps): move to scalo-py 2.32.21 and cnsa2 TLS by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1350
* fix(test): check a reconcile burst without timing the runner by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1351
* fix(appmgmt): bundle the plaintext opt-in keys from apps.yaml by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1352
* fix(appmgmt): avoid repeated reads and compiles by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1354
* fix(gitcrud): open forgejo review PRs with basic auth by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1355
* fix(deps): update clickhouse/clickhouse-server Docker tag to v26.3.77.6 by @renovate[bot] in https://github.com/hyperi-io/dfe-engine/pull/1312
* fix(deps): update github-actions by @renovate[bot] in https://github.com/hyperi-io/dfe-engine/pull/1313
* fix(test): set the TLS listener test client minimum to TLS 1.3 by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1356
* fix(sources): render app config once per reconcile by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1357
* fix(kafka): use kafka TLS exception for topic admin and sampler clients by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1358
* fix(deps): move to scalo-py 2.32.25 by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1353
* fix(sigma): correct Valhalla retry docstring and test by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1359
* docs(contributing): point at the HyperI contributing guide by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1360
* fix(lint): update ty 0.0.113 ignore comments by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1362
* fix(security): reject paths in pipeline build requests by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1361
* fix(security): limit aliases, depth and field sizes by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1363
* fix(security): limit sigma paths and body nesting by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1364
* fix(security): bound hunt intervals and alert templates by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1365
* fix(gitops): confine symlink reads and writes to checkout by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1367
* fix(sigma): skip rule files that fail to read or parse by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1368
* fix(alerts): check every channel the hunt runner sends to by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1366
* fix(test): fuzz the schedule, template and YAML parsers by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1371
* fix(schemas): reject an Elastic template that won't decode by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1369
* fix(sampler): cap bytes per sample read by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1370
* fix(test): fuzz the channel guard, sigma reader and template converter by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1372
* fix(api): resolve outbound URL hosts off the event loop by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1374
* fix(sources): process each bulk source once by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1375
* fix(api): cap account and org display fields by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1376
* fix(security): confine a caller-chosen stream receiver by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1373
* fix(deps): bump scalo to 2.32.27 by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1377
* fix(tests): stop warning on a producer pin ahead of its release by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1378
* fix(api): publish list sort, search and filter options in openapi.json by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1379
* fix(deps): move to scalo 2.32.29 and grippo 0.5.0 by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1380
* fix(deps): move to grippo 0.5.1 by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1381
* fix(e2e): merge held writes in the flows suite by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1383
* fix(test): record a fake server call before it replies by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1384
* fix(deps): move to scalo 2.32.31 and grippo 0.5.4 by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1385
* docs: bring the control-plane pages to the docs standard by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1387
* docs: bring the data-plane pages to the docs standard by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1389
* docs: bring the deployment and integrations pages to the docs standard by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1388
* fix(source): reserve the landing table name by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1392
* fix(gitops): commit a merged deploy's overlays by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1394
* fix(auth): admin first user and last-admin floor by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1397
* fix: stop logging hunt configs and attribute saves by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1396
* fix(sources): publish the reserved table names by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1398
* fix: engine TLS, gitops auth and version order by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1395
* docs: rewrite the README, architecture and API server pages by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1386
* docs: bring the top-level engine pages to the docs standard by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1390
* fix(hunts): keep channel URLs out of the alert log by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1400
* fix(gitops): run deploy-repo git on the forge TLS profile by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1402
* fix(clickhouse): share one TLS pool per context by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1401
* fix(sigma): run the git rules provider on the engine TLS profile by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1403
* fix(docs): fit the Entra sign-in diagram to the page by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1407
* fix(sources): read a deploy as applied once its apps land by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1408
* fix: engine API settings, gates and hunt alerts by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1406
* fix(deps): move to scalo 2.32.42 by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1409
* fix(sources): finish a merged delete and commit derived routing to main by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1410
* fix(test): allow scalo back-off jitter in hunt runner connect test by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1411
* docs: lay out the API route map in tables the docs standard allows by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1391
* fix(deps): move to scalo-py 2.32.45 and grippo 0.5.7 by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1412
* fix(docs): describe a source table's columns by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1415
* fix(schema): retry schema passes after dead-letter topic failures by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1418
* fix(docs): link CEL to cel.dev on every page that names it by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1417
* fix(deps): update dependency node to v26.15.0 by @renovate[bot] in https://github.com/hyperi-io/dfe-engine/pull/1416
* fix(docs): say the engine's CEL runs on grippo by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1419
* fix(auth): match a provisioned account on its exact identity by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1426
* fix(auth): link one subject per provider and read SCIM active strictly by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1428
* fix(deps): move to scalo 2.32.49 and grippo 0.5.10 by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1414
* fix(gitops): refresh the Argo app a push changed by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1430
* fix(gitops): wait out a running Argo refresh by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1431
* fix(tests): read the deploy target from the scaling route by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1432

## [1.22.95](https://github.com/hyperi-io/dfe-engine/compare/v1.22.94...v1.22.95) (2026-12-01)

### What's Changed
* fix(bootstrap): clear every schema-tree cache on re-seed by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1306
* fix(routing): list dormant sources' tables for the loader by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1307
* fix(schema): report declined overlay changes as a gauge by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1308
* test(contract): suggested values do not restrict input by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1309
* fix(apps): serve catalogue suggested values by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1310
* fix(cel): decode escapes in Tier 1 literals by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1311
* fix(cel): sync the classifier parity fixture to scalo-rs 2.14.51 by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1314
* fix(hyperdx): retry registration of deployed sources by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1315
* fix(orgs): stop storing the HyperDX team id on each org by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1317
* chore: tweak-rules-hunts by @kbrandt-hs in https://github.com/hyperi-io/dfe-engine/pull/1316
* fix(rules): name unknown fields in ClickHouse errors by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1319

## [1.22.94](https://github.com/hyperi-io/dfe-engine/compare/v1.22.93...v1.22.94) (2026-11-27)

### What's Changed
* fix(docs): point SHA refs at the rewritten history by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1286
* fix(sources): hold a production+team deploy until review merges by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1289
* fix(deps): raise the dfe-schemas floor to 0.2.33rc3 by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1287
* fix(expr): drop @config, check against dfe-schemas by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1292
* fix: stop listing catalogue framing and beats by @kazmosahebi in https://github.com/hyperi-io/dfe-engine/pull/1293
* fix(hunts): fix on-demand rule runs and hunt executions by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1291
* fix(docs): say what source:write reaches in the fetcher by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1294
* fix(docs): link the threat model from the RBAC page by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1299
* fix(rules): reject empty search filters with rule_empty_filter by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1296
* fix(sigma): keep provider secrets under sigma/ by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1300
* fix(sampling): cap logreducer clusters and anomaly rows by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1301
* fix: security and reliability fixes for 2.2.4 GA by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1302
* fix(orgs): cap org names at 64 characters by @kazmosahebi in https://github.com/hyperi-io/dfe-engine/pull/1298
* fix(docs): refer to diagram labels and endpoints in captions by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1303
* fix(synthetic): send credentials to all receiver names by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1304
* fix(schema): read the inherited header after the schemas re-seed by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1305

## [1.22.93](https://github.com/hyperi-io/dfe-engine/compare/v1.22.92...v1.22.93) (2026-11-23)

### What's Changed
* docs(architecture): say what dfe-infra holds by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1206
* docs(diagrams): house style for every Mermaid diagram by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1207
* fix(tests): pull Docker Hub test images through scalo's mirror by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1208
* docs(architecture): engine page to the standard, diagrams to 860 px by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1209
* docs(diagrams): drop per-diagram config from 12 non-flowchart diagrams by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1210
* docs(deployment): drop the trailing blank line in transports.md by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1211
* fix(e2e): drop acceptance step 2.7 by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1217
* fix(hunts): reject hunts that reference missing rule files by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1216
* fix(auth): limit system-granted org access (#1218) by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1218
* fix(auth): block org-keyed reads for system-bound tenant roles by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1219
* fix(schema): update comments on existing columns by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1220
* fix(source): test the default version for bare deploy and plan (#1222) by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1222
* fix(apps): return unknown status for apps with no scalo telemetry by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1223
* fix(auth): add a managed admin password setting by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1225
* fix(auth): add an ingest_admin role for machine feeds by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1226
* fix(orgs): name the org that runs the deployment by @kazmosahebi in https://github.com/hyperi-io/dfe-engine/pull/1224
* fix(hunts): cap rule condition operands and reject negated time bounds by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1228
* docs(sigma): say Sigma conversion is in beta by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1227
* test(secrets): register acme in the HA secrets test by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1229
* fix(auth): fix Docker password rotation hints by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1230
* fix(hunts): publish hunt_schedule from the runner by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1231
* fix(apps): reload receiver destinations without a restart by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1232
* fix(apps): reject extraEnv without an app environment directory by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1233
* fix(ci): default main releases to candidates by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1234
* fix(hunts): publish hunt_schedule on hunt change by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1235
* fix(api): remove retired transform-wasm compile and test proxy by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1221
* fix(catalogue): keep a receiver-only entry's match by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1236
* fix(dashboards): format counts and time values by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1237
* test(remote): name module servers by xdist worker by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1238
* fix(retention): apply the stored TTL to every table by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1239
* fix(deps): bump scalo to 2.32.10 by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1240
* fix(auth): org roles, sign-in links and re-auth by @kazmosahebi in https://github.com/hyperi-io/dfe-engine/pull/1241
* fix(tests): bind the views test admin to the deployment org by @catinspace-au in https://github.com/hyperi-io/dfe-engine/pull/1242
* fix(deps): update python:3.14-slim Docker digest to 9aaa474 by @renovate[bot] in https://github.com/hyperi-io/dfe-engine/pull/1184

## [1.22.92](https://github.com/hyperi-io/dfe-engine/compare/v1.22.91...v1.22.92) (2026-11-16)

### Bug Fixes

* **api:** fill setup-status merge command ([#1194](https://github.com/hyperi-io/dfe-engine/issues/1194)) ([a09d51c](https://github.com/hyperi-io/dfe-engine/commit/a09d51c132a9b3f1f3a74b98fc404fc4ff500338))
* **api:** fix catalogue, repository, fetcher status, rules ([#1198](https://github.com/hyperi-io/dfe-engine/issues/1198)) ([7b3dcf1](https://github.com/hyperi-io/dfe-engine/commit/7b3dcf19921f56851e5945ccec96665e1863e712))
* **appmgmt:** send dump units to the source topic ([#1192](https://github.com/hyperi-io/dfe-engine/issues/1192)) ([bd66928](https://github.com/hyperi-io/dfe-engine/commit/bd669284719aaf2e279b3b5919baff36f8b76158))
* **ci:** drop the engine runner-test pin ([#1205](https://github.com/hyperi-io/dfe-engine/issues/1205)) ([7196a3b](https://github.com/hyperi-io/dfe-engine/commit/7196a3b7fbc1ab257d692ccfefdfd4b91d9c8a86))
* **dashboards:** label the byte tiles as estimates ([#1204](https://github.com/hyperi-io/dfe-engine/issues/1204)) ([6c9b1b0](https://github.com/hyperi-io/dfe-engine/commit/6c9b1b011138f44aec0a1c1a9733f9fa982d1e5a))
* **dashboards:** measure ingested bytes without serialising _json ([#1203](https://github.com/hyperi-io/dfe-engine/issues/1203)) ([2338860](https://github.com/hyperi-io/dfe-engine/commit/23388603513491376041106133dba4b70704d536))
* **deps:** take dfe-schemas 0.2.32 for the HyperDX settings grants ([#1202](https://github.com/hyperi-io/dfe-engine/issues/1202)) ([e257cb2](https://github.com/hyperi-io/dfe-engine/commit/e257cb21d8831ac3b177bcc2cb9b5f4cf31391ed))
* **deps:** update clickhouse/clickhouse-server Docker tag to v26.3.62.3 ([8ef4560](https://github.com/hyperi-io/dfe-engine/commit/8ef456078a7745e5214e2da746fc177c392c5236))
* **e2e:** clear stale xfails, correct three docstrings ([#1175](https://github.com/hyperi-io/dfe-engine/issues/1175)) ([2566d4e](https://github.com/hyperi-io/dfe-engine/commit/2566d4e389ac99f4e78ed13860384b9cafc5b8be))
* **engine:** fix test, unused argument and docstrings ([5d4e20b](https://github.com/hyperi-io/dfe-engine/commit/5d4e20b690b9515957fe94cfd286c0157ab40165))
* **hunts:** a direct-query hunt has a detail page ([#1193](https://github.com/hyperi-io/dfe-engine/issues/1193)) ([66b124d](https://github.com/hyperi-io/dfe-engine/commit/66b124d67db924785c2825998042223f535fa676))
* **hunts:** a failed first fire does not skip the first window ([#1197](https://github.com/hyperi-io/dfe-engine/issues/1197)) ([17ab1ab](https://github.com/hyperi-io/dfe-engine/commit/17ab1abaf1bcdc96fb319199833437fd8565cdf0))
* **hunts:** a second re-enable clears the stop ([#1195](https://github.com/hyperi-io/dfe-engine/issues/1195)) ([1433ec2](https://github.com/hyperi-io/dfe-engine/commit/1433ec2b04d116b88f4fa6522999f2ef1b16c552))
* **hunts:** enabled flag, auto-disable on limits ([#1191](https://github.com/hyperi-io/dfe-engine/issues/1191)) ([b342190](https://github.com/hyperi-io/dfe-engine/commit/b3421909ec62af39462dcb1a8da2d9ec4744f66c))
* **hunts:** measure hunt CPU for smoothing ([#1196](https://github.com/hyperi-io/dfe-engine/issues/1196)) ([97a58c7](https://github.com/hyperi-io/dfe-engine/commit/97a58c7967f08f4e51b335c4eae4263f736793b1))
* **hunts:** move rate-hunt offsets to flatten ClickHouse load ([#1185](https://github.com/hyperi-io/dfe-engine/issues/1185)) ([3c5f278](https://github.com/hyperi-io/dfe-engine/commit/3c5f27805c4feb9aad624c9db586d9574e082fbf))
* **image:** let the container build place THIRD-PARTY-NOTICES ([44615bd](https://github.com/hyperi-io/dfe-engine/commit/44615bdda82f2613a4996e1145fcc8ebcb688586))
* **secrets:** test replicas sharing one OpenBao ([b7d7ebf](https://github.com/hyperi-io/dfe-engine/commit/b7d7ebf7e22cdb8eea8bf72034ebcb199de0facf))
* **system:** report the stack matching the running images ([#1171](https://github.com/hyperi-io/dfe-engine/issues/1171)) ([d827f0b](https://github.com/hyperi-io/dfe-engine/commit/d827f0b9e345350e8398f9754d80f32e58e7f1c2))
* **tests:** give throwaway test containers the owning pid ([#1200](https://github.com/hyperi-io/dfe-engine/issues/1200)) ([210832c](https://github.com/hyperi-io/dfe-engine/commit/210832c56554ef16dca3343fc325a9b14f06a86a))
* **tests:** move four producer contract pins ([#1199](https://github.com/hyperi-io/dfe-engine/issues/1199)) ([fa87447](https://github.com/hyperi-io/dfe-engine/commit/fa8744710edb26e5942844e42e5a35c4f834ce6a))
* **tests:** pin the busybox probe image by tag and digest ([a959a33](https://github.com/hyperi-io/dfe-engine/commit/a959a33e9e380ebf5dbbb00a984feb04ffcb87d7))
* **tests:** use synthetic filebeat corpus, drop tests/resources ([#1178](https://github.com/hyperi-io/dfe-engine/issues/1178)) ([1d4e66c](https://github.com/hyperi-io/dfe-engine/commit/1d4e66cb11ad8100a7b3773bbf849dc0b9be37b4))

## [1.22.91](https://github.com/hyperi-io/dfe-engine/compare/v1.22.90...v1.22.91) (2026-11-15)

### Bug Fixes

* **appmgmt:** read open connections as a total ([#1144](https://github.com/hyperi-io/dfe-engine/issues/1144)) ([fb90130](https://github.com/hyperi-io/dfe-engine/commit/fb90130e45264fbd05607dbc57aafc94ddc608d8))
* **capture:** stop seeding the loader's disable lists ([#1165](https://github.com/hyperi-io/dfe-engine/issues/1165)) ([575efc7](https://github.com/hyperi-io/dfe-engine/commit/575efc7a5bbe2bd6cbffde5c3a3079c0838d494f)), closes [hyperi-io/dfe-loader#347](https://github.com/hyperi-io/dfe-loader/issues/347) [hyperi-io/dfe-loader#347](https://github.com/hyperi-io/dfe-loader/issues/347)
* **deps:** take opentelemetry-api 1.45.2 for CVE-2026-126360 ([1d175b0](https://github.com/hyperi-io/dfe-engine/commit/1d175b087686d771c2d813ae05b427f2f2e26b5a))
* **gitcrud:** walk the deploy repo once per head ([#1143](https://github.com/hyperi-io/dfe-engine/issues/1143)) ([09085f9](https://github.com/hyperi-io/dfe-engine/commit/09085f9b9b9df4b3e773ce262933b11be4b3a082))
* **image:** copy THIRD-PARTY-NOTICES from dist instead of the tree ([#1153](https://github.com/hyperi-io/dfe-engine/issues/1153)) ([f15039d](https://github.com/hyperi-io/dfe-engine/commit/f15039d5adf0dd88d6754cb8f692a387bcebaaf9))
* **rules:** build a rule from a stored condition and preview it ([#1169](https://github.com/hyperi-io/dfe-engine/issues/1169)) ([b7a5e29](https://github.com/hyperi-io/dfe-engine/commit/b7a5e29f281f0e9a88334ce7d22cc98995e3e1c9))
* **schema:** say what the lease table's TTL does after an idle week ([#1151](https://github.com/hyperi-io/dfe-engine/issues/1151)) ([173e84c](https://github.com/hyperi-io/dfe-engine/commit/173e84c80bc998e5a7291f0249d4f7c8556282e5))
* **secrets:** mint passwords and keys from letters and digits ([#1168](https://github.com/hyperi-io/dfe-engine/issues/1168)) ([4180ddf](https://github.com/hyperi-io/dfe-engine/commit/4180ddf70e5e201fede70ad6aac8326eb2a13b6e))
* **types:** clear the diagnostics ty 0.0.95 raises on the engine ([c11f9f3](https://github.com/hyperi-io/dfe-engine/commit/c11f9f334ad92086fb4e03e0d19f2a62d411ae62))

## [1.22.90](https://github.com/hyperi-io/dfe-engine/compare/v1.22.89...v1.22.90) (2026-11-12)

### Bug Fixes

* **api:** describe the base path and login in the OpenAPI spec ([2368e1b](https://github.com/hyperi-io/dfe-engine/commit/2368e1b5853ff5406b1f2c81e54ec31f11ddaf6c))
* **appmgmt:** run every fetcher source in one Compose fetcher ([4fee29e](https://github.com/hyperi-io/dfe-engine/commit/4fee29e0090008cc1974e497dda8cfefc6bf193b))
* **e2e:** give the alert hunt its source and allow batch redelivery ([5ec9e57](https://github.com/hyperi-io/dfe-engine/commit/5ec9e57264f176102536704a3b016d93125c40f1))
* **e2e:** read the app catalogue as a page in the flows suite ([494e914](https://github.com/hyperi-io/dfe-engine/commit/494e91487f3e4ec9f9c8c98cf2e8ac223dc38cfa))

## [1.22.89](https://github.com/hyperi-io/dfe-engine/compare/v1.22.88...v1.22.89) (2026-11-11)

### Bug Fixes

* **engine:** take tunables and type tables from config and dfe-schemas ([33e6892](https://github.com/hyperi-io/dfe-engine/commit/33e689286a40796bd233e5690a4eefcaa437511a))
* **engine:** type CEL _json hunt filters and use scalo Kafka providers ([7afc7d5](https://github.com/hyperi-io/dfe-engine/commit/7afc7d54158466998eed02b8d72235b01ecd5b12))
* **fieldmap:** read JSON view columns without failing on mixed types ([ee13335](https://github.com/hyperi-io/dfe-engine/commit/ee1333527c82f4a7a6709ebc652c300a3ddda0dc))
* **hyperdx:** return seed database and tables in connection response ([4f73538](https://github.com/hyperi-io/dfe-engine/commit/4f735383a394c54d81d46abaa072d573be954154))
* **schema:** render source tables through dfe-schemas' table renderer ([95d2466](https://github.com/hyperi-io/dfe-engine/commit/95d2466eaeed4879d91027b713f9572ae469ffa3))
* **schemas:** move to dfe-schemas 0.2.27 ([46787f8](https://github.com/hyperi-io/dfe-engine/commit/46787f836fe38cb64e4aec4fbdc73ad81586f68a))
* **schemas:** serve the column vocabulary ([ea8e845](https://github.com/hyperi-io/dfe-engine/commit/ea8e84580e72a7a87ce38da0ee75f6a32db7a0b5))
* **security:** contain profile paths under their schemas root ([a232ff0](https://github.com/hyperi-io/dfe-engine/commit/a232ff05d6431d713ae7a51500934d1813f950da))
* **security:** render profile caps as constraints ([361b9ab](https://github.com/hyperi-io/dfe-engine/commit/361b9abbaef4ab091708ae125c16228b3e0430e3))
* **services:** take app config defaults from each app's contract ([7b7238b](https://github.com/hyperi-io/dfe-engine/commit/7b7238bd47f50023289c4e3ed31440977c0b3248))

## [1.22.88](https://github.com/hyperi-io/dfe-engine/compare/v1.22.87...v1.22.88) (2026-11-11)

### Bug Fixes

* **ci:** run the dfe-engine-types sync on a GitHub-hosted runner ([cdcd7ea](https://github.com/hyperi-io/dfe-engine/commit/cdcd7eade5fe1ac4082f525d908f6b2485d60079))
* **hunts:** keep alert destination URLs in the secrets backend ([b3c6feb](https://github.com/hyperi-io/dfe-engine/commit/b3c6feb7efa67a5139cc6e99e040c7346419ea72))
* **keda:** read scaling pressure over two export intervals ([6dabc01](https://github.com/hyperi-io/dfe-engine/commit/6dabc016ad01a67088f0b0f8b0f639f62282f30a))
* **secrets:** reject unsupported providers at settings load ([6fac9f7](https://github.com/hyperi-io/dfe-engine/commit/6fac9f7ab8ef5ec5d9f889b2dd41bdeba6e5b229))

## [1.22.87](https://github.com/hyperi-io/dfe-engine/compare/v1.22.86...v1.22.87) (2026-11-10)

### Bug Fixes

* **api:** name the console feature in the API reference ([#1107](https://github.com/hyperi-io/dfe-engine/issues/1107)) ([a38768c](https://github.com/hyperi-io/dfe-engine/commit/a38768c351017bfd2860c23acca39128580611e9))
* **apps:** count CPU totals per stream so a stuck one adds nothing ([223d5da](https://github.com/hyperi-io/dfe-engine/commit/223d5daa2f94f6ad9f14ff0dbc0c8f6944801d06))
* **apps:** keep the hyperdx app id until dfe-infra renames it ([478be91](https://github.com/hyperi-io/dfe-engine/commit/478be91ee2c78c0f1c89de7fad000868db197671))
* **apps:** name the search console app dfe-hyperdx ([9ee1999](https://github.com/hyperi-io/dfe-engine/commit/9ee199948ade727029cfdf1e1b6e0f2420d07a7a))
* **apps:** rename search console from hyperdx to dfe-hyperdx ([acaa5f5](https://github.com/hyperi-io/dfe-engine/commit/acaa5f517e283970d9fa05121226177d1ffae0a6))
* **apps:** serve the Components page's metrics, totals and history ([#1104](https://github.com/hyperi-io/dfe-engine/issues/1104)) ([cf7ab63](https://github.com/hyperi-io/dfe-engine/commit/cf7ab6301428d3cdcb843766a7d1dd6b5fe7013e))
* **dlq:** show dead letters in console and block core source names ([7271c87](https://github.com/hyperi-io/dfe-engine/commit/7271c8755997d662d6635ed8bde1a96ecf798d7a))
* **licences:** refresh third-party notices for dfe-schemas 0.2.24 ([2fa1d8c](https://github.com/hyperi-io/dfe-engine/commit/2fa1d8c39747e75fff406ff061d40d4e3d1cbe81))

## [1.22.86](https://github.com/hyperi-io/dfe-engine/compare/v1.22.85...v1.22.86) (2026-11-10)

### Bug Fixes

* **dev:** run the e2e server natively on a Mac, with or without ClickHouse ([e28d36b](https://github.com/hyperi-io/dfe-engine/commit/e28d36be7ceea49ec330187e85ec5a63c389e8b9))

## [1.22.85](https://github.com/hyperi-io/dfe-engine/compare/v1.22.84...v1.22.85) (2026-11-10)

### Bug Fixes

* **schema:** remove the TTL that fails every schema lease read after an idle week ([86a476d](https://github.com/hyperi-io/dfe-engine/commit/86a476d38bf1fe4e8cce97a49bfb55cc08ca1285))

## [1.22.84](https://github.com/hyperi-io/dfe-engine/compare/v1.22.83...v1.22.84) (2026-11-09)

### Bug Fixes

* **config:** reject writes with nulls the app rejects ([#1098](https://github.com/hyperi-io/dfe-engine/issues/1098)) ([2ed5d2e](https://github.com/hyperi-io/dfe-engine/commit/2ed5d2e9d33ca67c17ede0085149e8bc4cf9be28))

## [1.22.83](https://github.com/hyperi-io/dfe-engine/compare/v1.22.82...v1.22.83) (2026-11-09)

### Bug Fixes

* **auth:** make setup-status cheap enough for the console probe ([#1097](https://github.com/hyperi-io/dfe-engine/issues/1097)) ([4697490](https://github.com/hyperi-io/dfe-engine/commit/469749059d0a7e04a9a347a25e70656f05a5441f))

## [1.22.82](https://github.com/hyperi-io/dfe-engine/compare/v1.22.81...v1.22.82) (2026-11-09)

### Bug Fixes

* **auth:** check credentials before revealing account state ([ddeaa87](https://github.com/hyperi-io/dfe-engine/commit/ddeaa873f8b71e33cfc2bf072391bc296bbaa77f))
* **auth:** refuse account and group names that differ only in case ([0b16eb1](https://github.com/hyperi-io/dfe-engine/commit/0b16eb15f5322048d3bdb9d37888ac6842bc34c7))
* **deps:** raise the oauthlib floor to 4.0.1 for CVE-2026-49272 ([a635099](https://github.com/hyperi-io/dfe-engine/commit/a6350990cde8d92d29cdada057de0889718aefe5))
* **deps:** update dependency node to v26 ([9ad2c9d](https://github.com/hyperi-io/dfe-engine/commit/9ad2c9d65cb401faab3a249e7f522f3ae776b793))
* **e2e:** keep the seeds to the data they write ([3d280d2](https://github.com/hyperi-io/dfe-engine/commit/3d280d2228e88accf7666a5ddc36537785523764))
* **engine:** stop setup-status scan early, restore e2e admin link ([#1092](https://github.com/hyperi-io/dfe-engine/issues/1092)) ([cc46d3e](https://github.com/hyperi-io/dfe-engine/commit/cc46d3eb1de8466960bef7c6d9138ebec318aec3))
* **gitops:** stop deploy-repo batches blocking reads until commit ([4e13c76](https://github.com/hyperi-io/dfe-engine/commit/4e13c767d3b994d4827f6f20f9ac866c60084592))
* **hunts:** stop two pods both winning one claim ([685392b](https://github.com/hyperi-io/dfe-engine/commit/685392b9c2fbac459e99f6adaa46f37f21e23a35))
* **image:** ship third-party notices for every Python dependency ([7074b7b](https://github.com/hyperi-io/dfe-engine/commit/7074b7b2d31454231e2cd8a365852b702de94529))
* **licences:** name exact licences for four shipped dependencies ([#1096](https://github.com/hyperi-io/dfe-engine/issues/1096)) ([1fdd49e](https://github.com/hyperi-io/dfe-engine/commit/1fdd49e7b6d019631cfe6ca438ef9a6b6541004b))
* **licences:** ship GPL/LGPL texts and pass dfe-schemas licence gate ([b84313d](https://github.com/hyperi-io/dfe-engine/commit/b84313db65e34e70261aed22dfbfd10f3ef1e864))
* **sigma:** convert through pysigma-backend-clickhouse on pySigma 2 ([7690cd1](https://github.com/hyperi-io/dfe-engine/commit/7690cd1e8abfe010d3f0d189ef9baee3dbba2705))

## [1.22.81](https://github.com/hyperi-io/dfe-engine/compare/v1.22.80...v1.22.81) (2026-11-04)

### Bug Fixes

* **api:** use scalo 2.32.5 API response formats ([#1073](https://github.com/hyperi-io/dfe-engine/issues/1073)) ([db61a4a](https://github.com/hyperi-io/dfe-engine/commit/db61a4a21031ac2e72b3ac1d8fe6f21b8001f7c4)), closes [#958](https://github.com/hyperi-io/dfe-engine/issues/958)
* **api:** use scalo 2.32.5 API response formats ([#1073](https://github.com/hyperi-io/dfe-engine/issues/1073)) ([2ab313f](https://github.com/hyperi-io/dfe-engine/commit/2ab313fab3c34196f4f645b37afc8b7624d32ef3)), closes [#958](https://github.com/hyperi-io/dfe-engine/issues/958)
* **auth:** delete the unused document-store backend ([#1066](https://github.com/hyperi-io/dfe-engine/issues/1066)) ([bfb5036](https://github.com/hyperi-io/dfe-engine/commit/bfb50361e5f85d3466d6c232dcd10ca4dad7cb18))
* **auth:** require the engine's client_id in OIDC token aud ([#1071](https://github.com/hyperi-io/dfe-engine/issues/1071)) ([2d83e8b](https://github.com/hyperi-io/dfe-engine/commit/2d83e8b1c0ce63e1004569c02c3193993765c50c))
* **deps:** pin dfe-schemas 0.2.23 ([#1068](https://github.com/hyperi-io/dfe-engine/issues/1068)) ([6ce63d3](https://github.com/hyperi-io/dfe-engine/commit/6ce63d3197b2e5feec901200b918755c8510d577))
* **engine:** remove dead code and shrink the vulture whitelist ([#1065](https://github.com/hyperi-io/dfe-engine/issues/1065)) ([dc16d99](https://github.com/hyperi-io/dfe-engine/commit/dc16d99541e7a0f81ebea5817c73087eaee52bc6))
* **hunts:** detect rows delayed by replica lag or late commits ([c143cd5](https://github.com/hyperi-io/dfe-engine/commit/c143cd52499ebe2023e952eac3fd8918a344e078))
* **metrics:** report CPU seconds as cores used ([#1062](https://github.com/hyperi-io/dfe-engine/issues/1062)) ([2afcbb9](https://github.com/hyperi-io/dfe-engine/commit/2afcbb952dc183869531567ba6594de4916c9f21)), closes [#1052](https://github.com/hyperi-io/dfe-engine/issues/1052)
* **registries:** drop the raw git commit path ([#1075](https://github.com/hyperi-io/dfe-engine/issues/1075)) ([e54efce](https://github.com/hyperi-io/dfe-engine/commit/e54efce863522d0d675f4a5406409e3d6e215f8d))
* **schema:** one applier reads every CREATE with sqlglot tokens ([#1072](https://github.com/hyperi-io/dfe-engine/issues/1072)) ([e415c21](https://github.com/hyperi-io/dfe-engine/commit/e415c21c2b28c18b62b1b2e7a23f10950385d433))
* **scim:** reject unsupported list filters ([#1074](https://github.com/hyperi-io/dfe-engine/issues/1074)) ([6472243](https://github.com/hyperi-io/dfe-engine/commit/64722431817bf65525a5804b983ecefed8a7554b))
* **settings:** table-drive env routes, drop unread fields ([#1077](https://github.com/hyperi-io/dfe-engine/issues/1077)) ([8684233](https://github.com/hyperi-io/dfe-engine/commit/86842335cd1f8ff85b06fd3e1ac5c7e92fab596f))

## [1.22.80](https://github.com/hyperi-io/dfe-engine/compare/v1.22.79...v1.22.80) (2026-11-03)

### Bug Fixes

* **appmgmt:** match bundled apps.yaml to archiver env rename ([#1056](https://github.com/hyperi-io/dfe-engine/issues/1056)) ([005a0cf](https://github.com/hyperi-io/dfe-engine/commit/005a0cf151e6aa13a7b61e9334c49804d56dff5d))
* **appmgmt:** write transform env under each app's prefix ([#1059](https://github.com/hyperi-io/dfe-engine/issues/1059)) ([cd48219](https://github.com/hyperi-io/dfe-engine/commit/cd4821902a26576e76ca02f60a79a23d6303afc8))
* **engine:** read env under DFE_ENGINE_ ([#1058](https://github.com/hyperi-io/dfe-engine/issues/1058)) ([b3a8fcd](https://github.com/hyperi-io/dfe-engine/commit/b3a8fcde4718f2022ff3cfe4cd951f339dedcb61))
* **loader:** stop seeding raw_source_fields with logoriginal ([f19f0f1](https://github.com/hyperi-io/dfe-engine/commit/f19f0f19f79372e0c9d5a21a1c61e69ace7c3fc2))
* **settings:** stop reading unprefixed and retired env names ([#1060](https://github.com/hyperi-io/dfe-engine/issues/1060)) ([34cebbe](https://github.com/hyperi-io/dfe-engine/commit/34cebbe0e0b9b71ee925099518eaeb5e1b7bc46d))
* **sources:** support external origins and transforms on the bus ([#1061](https://github.com/hyperi-io/dfe-engine/issues/1061)) ([8ed1640](https://github.com/hyperi-io/dfe-engine/commit/8ed1640a0635dc96f86ba51ea73d74fb73700b00))
* **tests:** pin the contract tests to dfe-loader v1.18.62 ([#1055](https://github.com/hyperi-io/dfe-engine/issues/1055)) ([87dc9f4](https://github.com/hyperi-io/dfe-engine/commit/87dc9f44bd87087804fc85fc51609d0aaf6ff080))

## [1.22.79](https://github.com/hyperi-io/dfe-engine/compare/v1.22.78...v1.22.79) (2026-11-02)

### Bug Fixes

* a propagate that fails part way reports the branches it opened ([#1023](https://github.com/hyperi-io/dfe-engine/issues/1023)) ([1756f75](https://github.com/hyperi-io/dfe-engine/commit/1756f75da4466b538132415bd9598b531c9f1d5b))
* a routing push has Argo CD hard-refresh the Applications it changed ([#1026](https://github.com/hyperi-io/dfe-engine/issues/1026)) ([91c22ea](https://github.com/hyperi-io/dfe-engine/commit/91c22ea49068d2ba2bcaa9dff985ec85c116a175))
* a rule whose condition ClickHouse cannot plan is refused at save ([#1020](https://github.com/hyperi-io/dfe-engine/issues/1020)) ([398fd19](https://github.com/hyperi-io/dfe-engine/commit/398fd19c9cb68e85df9fe82e789683ab389fc5d5))
* a slow schema-lease claim no longer blocks its own engine for the whole lease ([#1018](https://github.com/hyperi-io/dfe-engine/issues/1018)) ([0eed867](https://github.com/hyperi-io/dfe-engine/commit/0eed867394da2d52dc1e969b05b16d8549bde70d))
* answer bad names and bodies 4xx instead of 500 ([#1043](https://github.com/hyperi-io/dfe-engine/issues/1043)) ([551ad75](https://github.com/hyperi-io/dfe-engine/commit/551ad7550bc14874b9c446912aa3cffbdbffee24))
* built-in roles re-apply on boot and a provider issuer can be updated ([#1022](https://github.com/hyperi-io/dfe-engine/issues/1022)) ([a2d4c38](https://github.com/hyperi-io/dfe-engine/commit/a2d4c38a58dfdc4e2aa4fa347cc9de11241f00bf))
* clear the CI warnings and close four holes in the governance dials ([#1044](https://github.com/hyperi-io/dfe-engine/issues/1044)) ([63f0fe2](https://github.com/hyperi-io/dfe-engine/commit/63f0fe2f8d3ec4bfa6885822bd6d3e5ba9628dc0))
* **deps:** update 2.2.2 producers and contract fixtures ([#1047](https://github.com/hyperi-io/dfe-engine/issues/1047)) ([ccad0e6](https://github.com/hyperi-io/dfe-engine/commit/ccad0e6f26c0dcf054d72de83a889038954fadd7))
* filter the source catalogue by tag ([#1030](https://github.com/hyperi-io/dfe-engine/issues/1030)) ([7947758](https://github.com/hyperi-io/dfe-engine/commit/7947758e99cc1fd98aba2bc878373c88786f0a96))
* let the source catalogue answer per engine, including stored entries ([#1041](https://github.com/hyperi-io/dfe-engine/issues/1041)) ([163ba0d](https://github.com/hyperi-io/dfe-engine/commit/163ba0d26bed7543c64a693255d16c4d0ed3c821))
* list sources for a caller whose source:read is bound to orgs ([#1032](https://github.com/hyperi-io/dfe-engine/issues/1032)) ([d06e8d5](https://github.com/hyperi-io/dfe-engine/commit/d06e8d5b5eea7444fa2c38020c97cfff9414c20a)), closes [#1031](https://github.com/hyperi-io/dfe-engine/issues/1031)
* open a source read to a caller whose source:read is bound to orgs ([#1035](https://github.com/hyperi-io/dfe-engine/issues/1035)) ([39fab56](https://github.com/hyperi-io/dfe-engine/commit/39fab56d01783a850d3d14382b75add223284c35)), closes [#1033](https://github.com/hyperi-io/dfe-engine/issues/1033)
* open the remaining source reads to a caller whose source:read is bound to orgs ([#1038](https://github.com/hyperi-io/dfe-engine/issues/1038)) ([22ac9f7](https://github.com/hyperi-io/dfe-engine/commit/22ac9f7cf9211c0c7d2b44f351e110157f403942)), closes [#1037](https://github.com/hyperi-io/dfe-engine/issues/1037)
* pull test images through the Docker Hub mirror and run the parity tests in CI ([#1036](https://github.com/hyperi-io/dfe-engine/issues/1036)) ([3e4a31d](https://github.com/hyperi-io/dfe-engine/commit/3e4a31d840cbc72fc739c3245ca63a973831c504))
* refuse VRL transforms that call get_env_var, http_request and the other host functions ([#1021](https://github.com/hyperi-io/dfe-engine/issues/1021)) ([2b2d6f2](https://github.com/hyperi-io/dfe-engine/commit/2b2d6f2d3bdffcd38211dd15645a7126d822ec27))
* stop splitting a single-string groups claim on whitespace ([#1017](https://github.com/hyperi-io/dfe-engine/issues/1017)) ([6429475](https://github.com/hyperi-io/dfe-engine/commit/64294752ff8c0f09631e79fe8ec84113a592fcda))
* **tests:** let the next lease applier wait out a lagging replica ([#1054](https://github.com/hyperi-io/dfe-engine/issues/1054)) ([6c4d0b6](https://github.com/hyperi-io/dfe-engine/commit/6c4d0b61e02d7175fb31db7b02f81ab47772012b))
* the e2e seed names the transforms it deploys, and a save judges the version it writes ([#1025](https://github.com/hyperi-io/dfe-engine/issues/1025)) ([6e858db](https://github.com/hyperi-io/dfe-engine/commit/6e858db8601d87e326487d0edd364551be8d6e2f))
* the hunt runner sends a matched fire to the hunt's alert destinations ([#1028](https://github.com/hyperi-io/dfe-engine/issues/1028)) ([5ad66b4](https://github.com/hyperi-io/dfe-engine/commit/5ad66b4117e95a3e80c1387930907e2b0c2cc2f8))

## [1.22.78](https://github.com/hyperi-io/dfe-engine/compare/v1.22.77...v1.22.78) (2026-10-28)

### Bug Fixes

* an empty DFE_KAFKA_BOOTSTRAP_SERVERS means no broker, and a bus without one is refused ([#1001](https://github.com/hyperi-io/dfe-engine/issues/1001)) ([aea4d4c](https://github.com/hyperi-io/dfe-engine/commit/aea4d4c2a04222e9f3c86a403f0cdd19054e994a))
* archiver contract fixture, unknown profile type answers 400, hunt-runner process gauges ([#1013](https://github.com/hyperi-io/dfe-engine/issues/1013)) ([073da33](https://github.com/hyperi-io/dfe-engine/commit/073da33d5fbf69c2843f053ac9437cb350143c8c))
* declare the repo classification as product ([#1007](https://github.com/hyperi-io/dfe-engine/issues/1007)) ([f556575](https://github.com/hyperi-io/dfe-engine/commit/f556575aa49384e200cf7416810fc1619fb386c1))
* read the hunt detection columns from dfe-schemas ([#1016](https://github.com/hyperi-io/dfe-engine/issues/1016)) ([8d3face](https://github.com/hyperi-io/dfe-engine/commit/8d3face1cbda531793271c834d17ca8b53981792))
* refuse a dfe database that predates Replicated with one reason ([#1002](https://github.com/hyperi-io/dfe-engine/issues/1002)) ([95a7b47](https://github.com/hyperi-io/dfe-engine/commit/95a7b478a71a9b17bfb06771eddde068cfb9d0e0))
* refuse archive on a profile that runs no archiver unasked and has none deployed ([#1003](https://github.com/hyperi-io/dfe-engine/issues/1003)) ([830df6f](https://github.com/hyperi-io/dfe-engine/commit/830df6fd2534d311a031231ff0e1c78bc1c97bd5))
* refuse sources that need a per-source app on a gRPC deployment ([#999](https://github.com/hyperi-io/dfe-engine/issues/999)) ([3c824d2](https://github.com/hyperi-io/dfe-engine/commit/3c824d2a76619112d88b3757b4b997e5beb4c410))
* run the ClickHouse function-drift tests in CI against a pinned clickhouse-local ([#1004](https://github.com/hyperi-io/dfe-engine/issues/1004)) ([f11fe21](https://github.com/hyperi-io/dfe-engine/commit/f11fe21fdeff750321deac1dee10e4cc40d41855))
* say how to fix a missing schema or a meta schema import conflict ([#1008](https://github.com/hyperi-io/dfe-engine/issues/1008)) ([f0c90a8](https://github.com/hyperi-io/dfe-engine/commit/f0c90a8fc658a17c167cf2e5bb5b383a3987cd7d))
* send CLI array options as the JSON arrays the API schema declares ([#1006](https://github.com/hyperi-io/dfe-engine/issues/1006)) ([6724ec6](https://github.com/hyperi-io/dfe-engine/commit/6724ec6d9ed0446b439bc4a1ebe8657894c76940)), closes [#1005](https://github.com/hyperi-io/dfe-engine/issues/1005)
* take dfe-schemas 0.2.19 ([#1012](https://github.com/hyperi-io/dfe-engine/issues/1012)) ([67a3c61](https://github.com/hyperi-io/dfe-engine/commit/67a3c61f27cde676c4344ec79e49e483f236eeb6))
* take the dependencies to their latest locked releases ([#1014](https://github.com/hyperi-io/dfe-engine/issues/1014)) ([1072087](https://github.com/hyperi-io/dfe-engine/commit/1072087b0ffb41d68df054586cbef92f1c27ff23))

## [1.22.77](https://github.com/hyperi-io/dfe-engine/compare/v1.22.76...v1.22.77) (2026-10-26)

### Bug Fixes

* fix source catalogue ([#993](https://github.com/hyperi-io/dfe-engine/issues/993)) ([a0a3939](https://github.com/hyperi-io/dfe-engine/commit/a0a3939aa2e54f5f5ec97120633eda050425df28))
* release the bulk catalogue endpoint ([#995](https://github.com/hyperi-io/dfe-engine/issues/995)) ([51b1b89](https://github.com/hyperi-io/dfe-engine/commit/51b1b89a02cb73510c1d299281ba74a1a6cd8704)), closes [#993](https://github.com/hyperi-io/dfe-engine/issues/993)

## [1.22.76](https://github.com/hyperi-io/dfe-engine/compare/v1.22.75...v1.22.76) (2026-10-26)

### Bug Fixes

* declare the receiver record cap as chart-supplied config ([#992](https://github.com/hyperi-io/dfe-engine/issues/992)) ([40de398](https://github.com/hyperi-io/dfe-engine/commit/40de398cff0a74294101c0e15d92c10083957396))
* let a source set the elastic transform's agentless mode ([#991](https://github.com/hyperi-io/dfe-engine/issues/991)) ([2a5162f](https://github.com/hyperi-io/dfe-engine/commit/2a5162fcaf47ebb90a92575f80cb309c5fa03a06))

## [1.22.75](https://github.com/hyperi-io/dfe-engine/compare/v1.22.74...v1.22.75) (2026-10-26)

### Bug Fixes

* default a catalogue Source to beats when it lists beats ([#990](https://github.com/hyperi-io/dfe-engine/issues/990)) ([7034c58](https://github.com/hyperi-io/dfe-engine/commit/7034c587d977c4e5ca643f307e7d98f9def69dc8))

## [1.22.74](https://github.com/hyperi-io/dfe-engine/compare/v1.22.73...v1.22.74) (2026-10-25)

### Bug Fixes

* **deps:** update the python and uv base image digests ([8dc9c0c](https://github.com/hyperi-io/dfe-engine/commit/8dc9c0c8ddab0021d148f61ea8d5f0de17441d5c))

## [1.22.73](https://github.com/hyperi-io/dfe-engine/compare/v1.22.72...v1.22.73) (2026-10-25)

### Bug Fixes

* hand dfe-hyperdx a viewer role for an account that cannot author ([#981](https://github.com/hyperi-io/dfe-engine/issues/981)) ([4dd5b99](https://github.com/hyperi-io/dfe-engine/commit/4dd5b99f0acb66789188eb5d6f81a6cf78050623))

## [1.22.72](https://github.com/hyperi-io/dfe-engine/compare/v1.22.71...v1.22.72) (2026-10-25)

### Bug Fixes

* let an org-bound holder use the usage, sampler, task and schema reads ([#978](https://github.com/hyperi-io/dfe-engine/issues/978)) ([14ae763](https://github.com/hyperi-io/dfe-engine/commit/14ae763e9be3715748823e87e0a4e94233a83c86))
* refuse a scoped role that grants anything beyond reads ([#979](https://github.com/hyperi-io/dfe-engine/issues/979)) ([f304abf](https://github.com/hyperi-io/dfe-engine/commit/f304abf6368c41a4a78bf10e272245d32613ba67))

## [1.22.71](https://github.com/hyperi-io/dfe-engine/compare/v1.22.70...v1.22.71) (2026-10-25)

### Bug Fixes

* give an OIDC login's directory lookup one overall deadline ([#975](https://github.com/hyperi-io/dfe-engine/issues/975)) ([6fc3063](https://github.com/hyperi-io/dfe-engine/commit/6fc306321e1b2679aee506efda4017bade4954f0)), closes [#974](https://github.com/hyperi-io/dfe-engine/issues/974)
* **security:** refuse the four ClickHouse 26.10 table functions the guard missed ([#976](https://github.com/hyperi-io/dfe-engine/issues/976)) ([d6c84d2](https://github.com/hyperi-io/dfe-engine/commit/d6c84d2e1327cee3f32ba4b4db2e3977768e9003))

## [1.22.70](https://github.com/hyperi-io/dfe-engine/compare/v1.22.69...v1.22.70) (2026-10-24)

### Bug Fixes

* expose ETag to cross-origin callers and move producer pins to the fleet releases ([#971](https://github.com/hyperi-io/dfe-engine/issues/971)) ([755dd17](https://github.com/hyperi-io/dfe-engine/commit/755dd17c77fa87ad50f038fa6fbae9c4626ab2b4))

## [1.22.69](https://github.com/hyperi-io/dfe-engine/compare/v1.22.68...v1.22.69) (2026-10-24)

### Bug Fixes

* refuse a stored fetcher route whose operator is not equals ([#970](https://github.com/hyperi-io/dfe-engine/issues/970)) ([c2eb966](https://github.com/hyperi-io/dfe-engine/commit/c2eb9661fbcb43c827cd7ce9318f588d3ae5158d))

## [1.22.68](https://github.com/hyperi-io/dfe-engine/compare/v1.22.67...v1.22.68) (2026-10-24)

### Bug Fixes

* compound Source conditions, rule ordering and compatibility profiles ([#969](https://github.com/hyperi-io/dfe-engine/issues/969)) ([ca16bac](https://github.com/hyperi-io/dfe-engine/commit/ca16bacb6d5b4bafe561e7d434dc515c1c9beb8a))

## [1.22.67](https://github.com/hyperi-io/dfe-engine/compare/v1.22.66...v1.22.67) (2026-10-24)

### Bug Fixes

* take scalo 2.32.1 for the secrets health log and filelock fix ([#968](https://github.com/hyperi-io/dfe-engine/issues/968)) ([e445b11](https://github.com/hyperi-io/dfe-engine/commit/e445b11d2ea43681450fb82488c2630cca242c5e))

## [1.22.66](https://github.com/hyperi-io/dfe-engine/compare/v1.22.65...v1.22.66) (2026-10-23)

### Bug Fixes

* seed dfe-transform-vector idle on the docker single ([#967](https://github.com/hyperi-io/dfe-engine/issues/967)) ([ad11849](https://github.com/hyperi-io/dfe-engine/commit/ad11849f896119bacedc0387b84a8090d969b247))

## [1.22.65](https://github.com/hyperi-io/dfe-engine/compare/v1.22.64...v1.22.65) (2026-10-23)

### Bug Fixes

* check a view's role gates at the scope each grant was given ([#965](https://github.com/hyperi-io/dfe-engine/issues/965)) ([fe5105a](https://github.com/hyperi-io/dfe-engine/commit/fe5105a14f96580834e2e96fdd3f00d05a734ef5))
* let a direct source name the elastic transform ([#966](https://github.com/hyperi-io/dfe-engine/issues/966)) ([6fe3f56](https://github.com/hyperi-io/dfe-engine/commit/6fe3f566d0d008141adbb734aae903e675482011))

## [1.22.64](https://github.com/hyperi-io/dfe-engine/compare/v1.22.63...v1.22.64) (2026-10-23)

### Bug Fixes

* offer catalogue sources by the deployed variant ([#964](https://github.com/hyperi-io/dfe-engine/issues/964)) ([c7deb96](https://github.com/hyperi-io/dfe-engine/commit/c7deb961fc0cba8dd83cb593e4aef065de15bbca))

## [1.22.63](https://github.com/hyperi-io/dfe-engine/compare/v1.22.62...v1.22.63) (2026-10-22)

### Bug Fixes

* read the source catalogue from dfe-schemas, not the transform image ([#963](https://github.com/hyperi-io/dfe-engine/issues/963)) ([0167c6d](https://github.com/hyperi-io/dfe-engine/commit/0167c6d20d5b7d9c5462a7d9ddefdfa5b8836453))

## [1.22.62](https://github.com/hyperi-io/dfe-engine/compare/v1.22.61...v1.22.62) (2026-10-22)

### Bug Fixes

* **backing:** count the resolver's sizing as declared ([#944](https://github.com/hyperi-io/dfe-engine/issues/944)) ([ae5c314](https://github.com/hyperi-io/dfe-engine/commit/ae5c314621dc1b1f1e656a20ef269bb35ac42f0d)), closes [#830](https://github.com/hyperi-io/dfe-engine/issues/830)

## [1.22.61](https://github.com/hyperi-io/dfe-engine/compare/v1.22.60...v1.22.61) (2026-10-22)

### Bug Fixes

* **orgs:** compile receiver auth per listener ([#943](https://github.com/hyperi-io/dfe-engine/issues/943)) ([842f375](https://github.com/hyperi-io/dfe-engine/commit/842f375842b3eec2480bedcf6fb4faf88b4241f9))
* place the synthetic marker in list tags ([#954](https://github.com/hyperi-io/dfe-engine/issues/954)) ([e7fbf97](https://github.com/hyperi-io/dfe-engine/commit/e7fbf9780bd5a6f0b2bf070ab345778c8d959359))

## [1.22.60](https://github.com/hyperi-io/dfe-engine/compare/v1.22.59...v1.22.60) (2026-10-22)

### Bug Fixes

* **auth:** make session ends outlive a restart ([#942](https://github.com/hyperi-io/dfe-engine/issues/942)) ([82887c4](https://github.com/hyperi-io/dfe-engine/commit/82887c4763aaf442d2a7ee1eb80b8ca9853d36b8))

## [1.22.59](https://github.com/hyperi-io/dfe-engine/compare/v1.22.58...v1.22.59) (2026-10-22)

### Bug Fixes

* **api:** derive operation ids, add the route map ([#940](https://github.com/hyperi-io/dfe-engine/issues/940)) ([ebbcec4](https://github.com/hyperi-io/dfe-engine/commit/ebbcec4c67ec6cd7f6e0369255f7eed9e1924af7))
* **orgs:** compile tenancy into receiver, loader and fetcher ([#941](https://github.com/hyperi-io/dfe-engine/issues/941)) ([57ab7ca](https://github.com/hyperi-io/dfe-engine/commit/57ab7ca4c2c6d0fbc9618f543c1b1392c27bad34))

## [1.22.58](https://github.com/hyperi-io/dfe-engine/compare/v1.22.57...v1.22.58) (2026-10-21)

### Bug Fixes

* engine GA batch for [#431](https://github.com/hyperi-io/dfe-engine/issues/431) [#493](https://github.com/hyperi-io/dfe-engine/issues/493) [#503](https://github.com/hyperi-io/dfe-engine/issues/503) [#589](https://github.com/hyperi-io/dfe-engine/issues/589) and the startup topic ensure ([#937](https://github.com/hyperi-io/dfe-engine/issues/937)) ([478130f](https://github.com/hyperi-io/dfe-engine/commit/478130f8986f51d7191a1f4933d01456dadf0c00))

## [1.22.57](https://github.com/hyperi-io/dfe-engine/compare/v1.22.56...v1.22.57) (2026-10-21)

### Bug Fixes

* engine GA batch for [#120](https://github.com/hyperi-io/dfe-engine/issues/120) [#429](https://github.com/hyperi-io/dfe-engine/issues/429) [#442](https://github.com/hyperi-io/dfe-engine/issues/442) [#504](https://github.com/hyperi-io/dfe-engine/issues/504) [#515](https://github.com/hyperi-io/dfe-engine/issues/515) ([#935](https://github.com/hyperi-io/dfe-engine/issues/935)) ([6727ddd](https://github.com/hyperi-io/dfe-engine/commit/6727ddd5f35cf006d5f602ee5579db67e28cf088))

## [1.22.56](https://github.com/hyperi-io/dfe-engine/compare/v1.22.55...v1.22.56) (2026-10-21)

### Bug Fixes

* read the schema lease with sequential consistency ([#934](https://github.com/hyperi-io/dfe-engine/issues/934)) ([e468b83](https://github.com/hyperi-io/dfe-engine/commit/e468b83c502a61163de1c7859fbe70c5552492cf))

## [1.22.55](https://github.com/hyperi-io/dfe-engine/compare/v1.22.54...v1.22.55) (2026-10-20)

### Bug Fixes

* **security:** update certifi to 2026.10.19 for GHSA-6q48-6c7w-9gw2 ([#933](https://github.com/hyperi-io/dfe-engine/issues/933)) ([1d0556d](https://github.com/hyperi-io/dfe-engine/commit/1d0556d0c830a151d3dba051e609c6bfd2169734))

## [1.22.54](https://github.com/hyperi-io/dfe-engine/compare/v1.22.53...v1.22.54) (2026-10-20)

### Bug Fixes

* default the loader org_id_field to _org_id, matching the loader ([#931](https://github.com/hyperi-io/dfe-engine/issues/931)) ([9c4cb37](https://github.com/hyperi-io/dfe-engine/commit/9c4cb3701b4ba720baf74c5d8711d6f1405092f3))

## [1.22.53](https://github.com/hyperi-io/dfe-engine/compare/v1.22.52...v1.22.53) (2026-10-20)

### Bug Fixes

* keep one schema lease holder and answer a batch push race with 409 ([#930](https://github.com/hyperi-io/dfe-engine/issues/930)) ([5954f0d](https://github.com/hyperi-io/dfe-engine/commit/5954f0df423db8b1e404aea17652e092ad790f30))

## [1.22.52](https://github.com/hyperi-io/dfe-engine/compare/v1.22.51...v1.22.52) (2026-10-20)

### Bug Fixes

* hold schema readiness, If-Match and deploy DDL to the schema lease ([#929](https://github.com/hyperi-io/dfe-engine/issues/929)) ([9585aad](https://github.com/hyperi-io/dfe-engine/commit/9585aad054f48a8f6e52c8997bfac541ee75d642))

## [1.22.51](https://github.com/hyperi-io/dfe-engine/compare/v1.22.50...v1.22.51) (2026-10-19)

### Bug Fixes

* **kafka:** create and converge topics a broker refuses compression.type on ([#928](https://github.com/hyperi-io/dfe-engine/issues/928)) ([ecc6efa](https://github.com/hyperi-io/dfe-engine/commit/ecc6efa840697f6ba0f93747b1020ddadd7933d0))

## [1.22.50](https://github.com/hyperi-io/dfe-engine/compare/v1.22.49...v1.22.50) (2026-10-19)

### Bug Fixes

* report usage per org and deployment-wide, with an Overview dashboard ([#927](https://github.com/hyperi-io/dfe-engine/issues/927)) ([0022d56](https://github.com/hyperi-io/dfe-engine/commit/0022d56aa2b5f5341065b66daf9cb31c1e9c8f7b))

## [1.22.49](https://github.com/hyperi-io/dfe-engine/compare/v1.22.48...v1.22.49) (2026-10-19)

### Bug Fixes

* **tests:** retry the e2e engine client while the engine is unreachable ([#926](https://github.com/hyperi-io/dfe-engine/issues/926)) ([1e8c739](https://github.com/hyperi-io/dfe-engine/commit/1e8c739454ef45222b1f7856c65aa129bb01a840))

## [1.22.48](https://github.com/hyperi-io/dfe-engine/compare/v1.22.47...v1.22.48) (2026-10-18)

### Bug Fixes

* clear the ty, vulture and docstring warnings ([#923](https://github.com/hyperi-io/dfe-engine/issues/923)) ([f87a47a](https://github.com/hyperi-io/dfe-engine/commit/f87a47aea93d986667c630c233ab9541795a9a81)), closes [#792](https://github.com/hyperi-io/dfe-engine/issues/792)
* rebuild on scalo 2.31.18, dfe-schemas 0.2.15 ([#925](https://github.com/hyperi-io/dfe-engine/issues/925)) ([65ad394](https://github.com/hyperi-io/dfe-engine/commit/65ad394e830c857cd017983ac88b14a9423f475c))
* **security:** refuse a values document that sets the egress app label ([#922](https://github.com/hyperi-io/dfe-engine/issues/922)) ([131cbdd](https://github.com/hyperi-io/dfe-engine/commit/131cbddcb47ccd4fda6253f5cb4d980c97ab4e10))
* **tests:** match e2e markers on JSON payloads too ([#919](https://github.com/hyperi-io/dfe-engine/issues/919)) ([c8f29eb](https://github.com/hyperi-io/dfe-engine/commit/c8f29ebd0441a3cde93a460e1dd8857ab6029397))
* **tests:** remove the dead docker fixture, fix the OIDC loop probe ([#920](https://github.com/hyperi-io/dfe-engine/issues/920)) ([dfb9e73](https://github.com/hyperi-io/dfe-engine/commit/dfb9e736c2afa452970732d3e65af109259b691c))
* **tests:** wait for the hook as well as the group in the failing-tick test ([#921](https://github.com/hyperi-io/dfe-engine/issues/921)) ([200d259](https://github.com/hyperi-io/dfe-engine/commit/200d259c9e8dff493cacac376dadd59b4875e68a))

## [1.22.47](https://github.com/hyperi-io/dfe-engine/compare/v1.22.46...v1.22.47) (2026-10-18)

### Bug Fixes

* reconcile retry, request-URL logs, transform pins ([#917](https://github.com/hyperi-io/dfe-engine/issues/917)) ([8dd7a59](https://github.com/hyperi-io/dfe-engine/commit/8dd7a599782d9539acba7eba474a2f2be7b1f7be))
* render ClickHouse DDL through dfe-schemas ([#918](https://github.com/hyperi-io/dfe-engine/issues/918)) ([8e643eb](https://github.com/hyperi-io/dfe-engine/commit/8e643ebc056f3069762a9ec3c22b6db5ad742063))
* render on scalo-service 2.14.15 ([5c362ab](https://github.com/hyperi-io/dfe-engine/commit/5c362abc7d5916765d9ca3b1da62b5bb758bb2e2))
* throughput tiles read every source table ([#914](https://github.com/hyperi-io/dfe-engine/issues/914)) ([d82c46a](https://github.com/hyperi-io/dfe-engine/commit/d82c46a3c4abe7b35ddbf79d5ce897387b302cd7)), closes [#891](https://github.com/hyperi-io/dfe-engine/issues/891)
* topic deploys, directory fallback, catalogue gaps ([#916](https://github.com/hyperi-io/dfe-engine/issues/916)) ([93974a8](https://github.com/hyperi-io/dfe-engine/commit/93974a85dcb71960549b7f0756ccd88311ac7050))

## [1.22.46](https://github.com/hyperi-io/dfe-engine/compare/v1.22.45...v1.22.46) (2026-10-17)

### Bug Fixes

* engine follow-ups from dfe-ui [#564](https://github.com/hyperi-io/dfe-engine/issues/564) testing ([c1f079b](https://github.com/hyperi-io/dfe-engine/commit/c1f079bc7ed312f29058276947e17816d83586ed))

## [1.22.45](https://github.com/hyperi-io/dfe-engine/compare/v1.22.44...v1.22.45) (2026-10-17)

### Bug Fixes

* **appmgmt:** mirror the loader sasl mechanism and fetcher ceiling from apps.yaml ([#899](https://github.com/hyperi-io/dfe-engine/issues/899)) ([e28ec33](https://github.com/hyperi-io/dfe-engine/commit/e28ec333bb45fffea97bc4ff0da47f983d6fe13f))
* **deps:** update ghcr.io/astral-sh/uv:python3.14-trixie-slim Docker digest to 112f897 ([#897](https://github.com/hyperi-io/dfe-engine/issues/897)) ([ee18476](https://github.com/hyperi-io/dfe-engine/commit/ee1847658c149abf08c0e866fbf73c6c32201d58))
* **deps:** update github-actions ([#860](https://github.com/hyperi-io/dfe-engine/issues/860)) ([acff194](https://github.com/hyperi-io/dfe-engine/commit/acff194de20ca03164525bdd91202f93a221d688))
* drop rbac_source, offload OIDC secret reads ([#907](https://github.com/hyperi-io/dfe-engine/issues/907)) ([a4cd856](https://github.com/hyperi-io/dfe-engine/commit/a4cd856558e342d0c22aba12d912418b7fb13565))
* hunt runner waits out a full ClickHouse ([#901](https://github.com/hyperi-io/dfe-engine/issues/901)) ([ae9d6b6](https://github.com/hyperi-io/dfe-engine/commit/ae9d6b691878c70fb13bdc0ba6367610fcb99496))
* keep the keda shim client on query errors ([#903](https://github.com/hyperi-io/dfe-engine/issues/903)) ([8501ced](https://github.com/hyperi-io/dfe-engine/commit/8501ced98759a59c62784277e67b4640e04971ad))
* landing name, source delete, HyperDX breaker ([#905](https://github.com/hyperi-io/dfe-engine/issues/905)) ([5030900](https://github.com/hyperi-io/dfe-engine/commit/50309005750e2958223efe7838fffda183052d69))
* leave archiver expression_fields unset ([#904](https://github.com/hyperi-io/dfe-engine/issues/904)) ([947f54e](https://github.com/hyperi-io/dfe-engine/commit/947f54e88b7b0952dcc5b1ea026b5b03ae830475))
* list transform SASL mechanism as deployed ([#911](https://github.com/hyperi-io/dfe-engine/issues/911)) ([8277230](https://github.com/hyperi-io/dfe-engine/commit/8277230e019ea788f0522b35cf047404bd694e8c))
* rebuild on scalo 2.31.17 ([c8f9dc5](https://github.com/hyperi-io/dfe-engine/commit/c8f9dc52a877460af37ecfdcaca17342eae3e7d3))
* remaining engine defects from the GA sweep ([#906](https://github.com/hyperi-io/dfe-engine/issues/906)) ([9178b1b](https://github.com/hyperi-io/dfe-engine/commit/9178b1bc15d1a0e0aeb373148c411548e0e1c4b3))
* **security:** close escalation and tenancy gaps ([#900](https://github.com/hyperi-io/dfe-engine/issues/900)) ([a5a4f29](https://github.com/hyperi-io/dfe-engine/commit/a5a4f2993d7dcdd1376bf81dee046cd0a81c6eb5)), closes [#842](https://github.com/hyperi-io/dfe-engine/issues/842) [#843](https://github.com/hyperi-io/dfe-engine/issues/843) [#762](https://github.com/hyperi-io/dfe-engine/issues/762) [#764](https://github.com/hyperi-io/dfe-engine/issues/764) [#417](https://github.com/hyperi-io/dfe-engine/issues/417) [#399](https://github.com/hyperi-io/dfe-engine/issues/399) [#417](https://github.com/hyperi-io/dfe-engine/issues/417) [#417](https://github.com/hyperi-io/dfe-engine/issues/417) [#417](https://github.com/hyperi-io/dfe-engine/issues/417) [#417](https://github.com/hyperi-io/dfe-engine/issues/417) [#764](https://github.com/hyperi-io/dfe-engine/issues/764) [#399](https://github.com/hyperi-io/dfe-engine/issues/399) [#399](https://github.com/hyperi-io/dfe-engine/issues/399)
* **security:** read each app's CH password ([#909](https://github.com/hyperi-io/dfe-engine/issues/909)) ([b83ad93](https://github.com/hyperi-io/dfe-engine/commit/b83ad931e64552a7fb82c17bbd18c085f2f61bdb))
* size source topics to the broker count ([#908](https://github.com/hyperi-io/dfe-engine/issues/908)) ([bdaeb64](https://github.com/hyperi-io/dfe-engine/commit/bdaeb6495f50a01e0d1601e912eaefd85957a329))
* take dfe-schemas 0.2.12 ([#902](https://github.com/hyperi-io/dfe-engine/issues/902)) ([a23e382](https://github.com/hyperi-io/dfe-engine/commit/a23e382e76ca01480cd33f537c4e298365649a8a))

## [1.22.44](https://github.com/hyperi-io/dfe-engine/compare/v1.22.43...v1.22.44) (2026-10-15)

### Bug Fixes

* **secrets:** store minted secrets right in AWS ([#898](https://github.com/hyperi-io/dfe-engine/issues/898)) ([81caeeb](https://github.com/hyperi-io/dfe-engine/commit/81caeeb45e3c5e8aeeafe13667673b7a6c570bc8))

## [1.22.43](https://github.com/hyperi-io/dfe-engine/compare/v1.22.42...v1.22.43) (2026-10-15)

### Bug Fixes

* drop the unread post-build test artefacts ([#889](https://github.com/hyperi-io/dfe-engine/issues/889)) ([3ac902a](https://github.com/hyperi-io/dfe-engine/commit/3ac902af263d8912e5489598e071d75e0d21329e))
* keep a source's omitted fields on update ([#890](https://github.com/hyperi-io/dfe-engine/issues/890)) ([9e6ffa6](https://github.com/hyperi-io/dfe-engine/commit/9e6ffa681ff34e41a278f5d030e560b43e9dc90e))

## [1.22.42](https://github.com/hyperi-io/dfe-engine/compare/v1.22.41...v1.22.42) (2026-10-14)

### Bug Fixes

* turn the sigma API off by default ([#888](https://github.com/hyperi-io/dfe-engine/issues/888)) ([bbb0a15](https://github.com/hyperi-io/dfe-engine/commit/bbb0a156b9ad39afae66a8624107a36944cfa0c7))

## [1.22.41](https://github.com/hyperi-io/dfe-engine/compare/v1.22.40...v1.22.41) (2026-10-14)

### Bug Fixes

* cap request bodies before they are buffered ([#883](https://github.com/hyperi-io/dfe-engine/issues/883)) ([da51387](https://github.com/hyperi-io/dfe-engine/commit/da51387f7448f628ecb8ce5c7ed14f523473d4d0))
* move the dfe-loader contract pin to v1.18.51 ([#882](https://github.com/hyperi-io/dfe-engine/issues/882)) ([aa73612](https://github.com/hyperi-io/dfe-engine/commit/aa736122687c25cd9de9d425009b8ffbd3ee04a7))
* read URL passwords with scalo's scanner ([#885](https://github.com/hyperi-io/dfe-engine/issues/885)) ([07947cc](https://github.com/hyperi-io/dfe-engine/commit/07947cc01e49d420194a687b74aac3c522536f28))
* write TLS keys and settings the apps read ([#884](https://github.com/hyperi-io/dfe-engine/issues/884)) ([87c0f32](https://github.com/hyperi-io/dfe-engine/commit/87c0f32b67e55cbfa16757d5e0795165715f0e40))

## [1.22.40](https://github.com/hyperi-io/dfe-engine/compare/v1.22.39...v1.22.40) (2026-10-14)

### Bug Fixes

* account management fine tuning ([#877](https://github.com/hyperi-io/dfe-engine/issues/877)) ([5d56fad](https://github.com/hyperi-io/dfe-engine/commit/5d56fad9794abac3d9ee8d88654352c5057af3ac))
* bump direct dependencies for GA ([#881](https://github.com/hyperi-io/dfe-engine/issues/881)) ([3afdb2f](https://github.com/hyperi-io/dfe-engine/commit/3afdb2fc7441942e30f2e1f5255d463a22bb355f))
* masking follow-ups and plainer messages ([#879](https://github.com/hyperi-io/dfe-engine/issues/879)) ([db83c66](https://github.com/hyperi-io/dfe-engine/commit/db83c669bb7878e4c8dc66bf14609cbf05054d16))
* report overlay guard refusals on validate ([#878](https://github.com/hyperi-io/dfe-engine/issues/878)) ([d2ccd14](https://github.com/hyperi-io/dfe-engine/commit/d2ccd147804d674cfbd9dc9b5dbdaa22afa7839e)), closes [#868](https://github.com/hyperi-io/dfe-engine/issues/868)

## [1.22.39](https://github.com/hyperi-io/dfe-engine/compare/v1.22.38...v1.22.39) (2026-10-14)

### Bug Fixes

* declare logreducer so smart sampling works ([#876](https://github.com/hyperi-io/dfe-engine/issues/876)) ([280b6e3](https://github.com/hyperi-io/dfe-engine/commit/280b6e39757ca62859cdb99828481da4cbba3fcc))
* no ClickHouse user for a group with no platform role and no org ([#873](https://github.com/hyperi-io/dfe-engine/issues/873)) ([c53c0b8](https://github.com/hyperi-io/dfe-engine/commit/c53c0b88ddeec177d37640b2c71b15409894b8bd))
* reset both recovery accounts durably ([#874](https://github.com/hyperi-io/dfe-engine/issues/874)) ([59ed7d1](https://github.com/hyperi-io/dfe-engine/commit/59ed7d1019cba33cd215574dd894bd08a29ce61d))
* retire dfe kafka lifecycle, give roleless groups no ClickHouse user ([#871](https://github.com/hyperi-io/dfe-engine/issues/871)) ([5766f9a](https://github.com/hyperi-io/dfe-engine/commit/5766f9a03d577f0b13bc40496c2f9b12461a3fc6)), closes [#866](https://github.com/hyperi-io/dfe-engine/issues/866) [#580](https://github.com/hyperi-io/dfe-engine/issues/580)
* use scalo's credential matcher, mask URL passwords whole ([#875](https://github.com/hyperi-io/dfe-engine/issues/875)) ([faa4c21](https://github.com/hyperi-io/dfe-engine/commit/faa4c215926a9c57a842f9864a83301a32d2839d)), closes [hyperi-io/scalo-py#51](https://github.com/hyperi-io/scalo-py/issues/51)

## [1.22.38](https://github.com/hyperi-io/dfe-engine/compare/v1.22.37...v1.22.38) (2026-10-14)

### Bug Fixes

* actions meet the infra overlay guards ([#867](https://github.com/hyperi-io/dfe-engine/issues/867)) ([a06671f](https://github.com/hyperi-io/dfe-engine/commit/a06671f778fc04c72817120b42488358628d7bbe))
* preview hunt rules in the runner's subquery ([#870](https://github.com/hyperi-io/dfe-engine/issues/870)) ([c41de9e](https://github.com/hyperi-io/dfe-engine/commit/c41de9e79ab543d8842ff106a4cfbb3210201c58))
* report managed backing, refuse inert sizing ([#863](https://github.com/hyperi-io/dfe-engine/issues/863)) ([4f3459e](https://github.com/hyperi-io/dfe-engine/commit/4f3459eff24835651ae464b679e94d07271d7d09))
* stop hunt labels shadowing source columns ([#869](https://github.com/hyperi-io/dfe-engine/issues/869)) ([a0e0cf2](https://github.com/hyperi-io/dfe-engine/commit/a0e0cf214ac0e772d35350d8e45c98f697b02cba)), closes [#845](https://github.com/hyperi-io/dfe-engine/issues/845)

## [1.22.37](https://github.com/hyperi-io/dfe-engine/compare/v1.22.36...v1.22.37) (2026-10-14)

### Bug Fixes

* back off failing hunts and omit config nulls ([#862](https://github.com/hyperi-io/dfe-engine/issues/862)) ([ba8823d](https://github.com/hyperi-io/dfe-engine/commit/ba8823d82ce7ba3704edd66d24828e734263e4b6))
* test defaults apply as pin then deploy ([#859](https://github.com/hyperi-io/dfe-engine/issues/859)) ([32101ad](https://github.com/hyperi-io/dfe-engine/commit/32101ad936de18407d0dc2590e757a3bac82f302))

## [1.22.36](https://github.com/hyperi-io/dfe-engine/compare/v1.22.35...v1.22.36) (2026-10-13)

### Bug Fixes

* let long instance names deploy now the release name is bounded ([#858](https://github.com/hyperi-io/dfe-engine/issues/858)) ([2c9b819](https://github.com/hyperi-io/dfe-engine/commit/2c9b8198bf7c184616d5b1adb121080ca3145c3d)), closes [hyperi-io/dfe-infra#704](https://github.com/hyperi-io/dfe-infra/issues/704)
* refuse instance names past the Helm cap ([#857](https://github.com/hyperi-io/dfe-engine/issues/857)) ([f07252b](https://github.com/hyperi-io/dfe-engine/commit/f07252bc5a3f8d37b3d7a8cfdf55cf2b603ed708))

## [1.22.35](https://github.com/hyperi-io/dfe-engine/compare/v1.22.34...v1.22.35) (2026-10-13)

### Bug Fixes

* bound keda-shim cache key, add shim metrics ([#852](https://github.com/hyperi-io/dfe-engine/issues/852)) ([8dcc952](https://github.com/hyperi-io/dfe-engine/commit/8dcc952b25221cbbae329d0ad7042bb214d05cad))
* close keda-shim clients dropped on a failure ([#851](https://github.com/hyperi-io/dfe-engine/issues/851)) ([76b74e4](https://github.com/hyperi-io/dfe-engine/commit/76b74e4345dd7c18001f0375198b955decf39240))
* hold the GA-pinned deps by range, and run every contract test in CI ([#850](https://github.com/hyperi-io/dfe-engine/issues/850)) ([b736be7](https://github.com/hyperi-io/dfe-engine/commit/b736be7a4fba2a33f0126f83ee12f20c664c317c))
* skip caching keda-shim cold_hold answers ([#855](https://github.com/hyperi-io/dfe-engine/issues/855)) ([d63a34e](https://github.com/hyperi-io/dfe-engine/commit/d63a34eb31ad1ca5f16471cddd733ddb78709c8a))

## [1.22.34](https://github.com/hyperi-io/dfe-engine/compare/v1.22.33...v1.22.34) (2026-10-13)

### Bug Fixes

* fix source application settings ([#848](https://github.com/hyperi-io/dfe-engine/issues/848)) ([0b06e9e](https://github.com/hyperi-io/dfe-engine/commit/0b06e9edb1d886ea3cc99d90347c2002c23b491f))
* scalo 2.31.10, dfe-schemas 0.2.11, two fixes ([#849](https://github.com/hyperi-io/dfe-engine/issues/849)) ([5b62414](https://github.com/hyperi-io/dfe-engine/commit/5b62414187af6a86f3b6fa52713ff8dd67117350))
* write the instance index by rename ([#847](https://github.com/hyperi-io/dfe-engine/issues/847)) ([20598ad](https://github.com/hyperi-io/dfe-engine/commit/20598ad2a30d0e156f305ec7f59ac392fad514f6))

## [1.22.33](https://github.com/hyperi-io/dfe-engine/compare/v1.22.32...v1.22.33) (2026-10-13)

### Bug Fixes

* let the groups API set a group's IdP link ([#844](https://github.com/hyperi-io/dfe-engine/issues/844)) ([4d8aea1](https://github.com/hyperi-io/dfe-engine/commit/4d8aea19717a5711de1784656aea6ff1ea79fd92)), closes [#758](https://github.com/hyperi-io/dfe-engine/issues/758)
* scalo 2.31.9 and .env before logger init ([#846](https://github.com/hyperi-io/dfe-engine/issues/846)) ([717c339](https://github.com/hyperi-io/dfe-engine/commit/717c3392d876a8bd1cd1a0fea0a05549279920d7))

## [1.22.32](https://github.com/hyperi-io/dfe-engine/compare/v1.22.31...v1.22.32) (2026-10-12)

### Bug Fixes

* key counter increases by cumulative stream ([#840](https://github.com/hyperi-io/dfe-engine/issues/840)) ([7706f4b](https://github.com/hyperi-io/dfe-engine/commit/7706f4b8c9e4db7b937361baa38e62fe68850505))

## [1.22.31](https://github.com/hyperi-io/dfe-engine/compare/v1.22.30...v1.22.31) (2026-10-12)

### Bug Fixes

* stop reading an unreadable ClickHouse as an absent table ([#839](https://github.com/hyperi-io/dfe-engine/issues/839)) ([63059e8](https://github.com/hyperi-io/dfe-engine/commit/63059e89cb7880578e0dd3058fb84de795e75898))

## [1.22.30](https://github.com/hyperi-io/dfe-engine/compare/v1.22.29...v1.22.30) (2026-10-12)

### Bug Fixes

* cap the dynamic subcolumns JSON table merges write ([#837](https://github.com/hyperi-io/dfe-engine/issues/837)) ([1810eb0](https://github.com/hyperi-io/dfe-engine/commit/1810eb02cd525bf5dc0b812994a0b1a3c05ca0b6))
* reconcile table settings when a source is redeployed ([#838](https://github.com/hyperi-io/dfe-engine/issues/838)) ([17d8ec9](https://github.com/hyperi-io/dfe-engine/commit/17d8ec9ffc3e283de3cd30f0e696ad3688ec879d))

## [1.22.29](https://github.com/hyperi-io/dfe-engine/compare/v1.22.28...v1.22.29) (2026-10-12)

### Bug Fixes

* add deploy bulk config endpoint ([#834](https://github.com/hyperi-io/dfe-engine/issues/834)) ([f54c895](https://github.com/hyperi-io/dfe-engine/commit/f54c895497e46ea801d0e8c416478cf4882d3446))
* **deps:** refresh the uv, python and setup-node digests ([#828](https://github.com/hyperi-io/dfe-engine/issues/828)) ([3f3b38a](https://github.com/hyperi-io/dfe-engine/commit/3f3b38ad96679d35596e03aa7cbd93613d7f1eab))
* difference console counter rates per pod ([#830](https://github.com/hyperi-io/dfe-engine/issues/830)) ([022b364](https://github.com/hyperi-io/dfe-engine/commit/022b364e81d07dfe49cd1e80638e0542b6446834))
* key scaling pressure series on the pod ([#827](https://github.com/hyperi-io/dfe-engine/issues/827)) ([200207c](https://github.com/hyperi-io/dfe-engine/commit/200207ca5ffb0a92ea7e111fb9df719617c388fc))
* key the console's pressure reading on the pod ([#829](https://github.com/hyperi-io/dfe-engine/issues/829)) ([ea639fe](https://github.com/hyperi-io/dfe-engine/commit/ea639fec72f1d6a0c830c56480c5bc0a8fd443c0)), closes [hyperi-io/scalo-rs#331](https://github.com/hyperi-io/scalo-rs/issues/331)
* per-series counter tiles on DFE Services ([#835](https://github.com/hyperi-io/dfe-engine/issues/835)) ([ea52070](https://github.com/hyperi-io/dfe-engine/commit/ea52070c12a3c05c61cc67c0eb5eccd6ec8b4e0a))
* read naive ClickHouse datetimes as UTC in the console ([#831](https://github.com/hyperi-io/dfe-engine/issues/831)) ([bd10855](https://github.com/hyperi-io/dfe-engine/commit/bd108555470f534f4296ad252ea59643ed1c1077))
* zero unrecorded counters for live data-path apps ([#836](https://github.com/hyperi-io/dfe-engine/issues/836)) ([dd20c28](https://github.com/hyperi-io/dfe-engine/commit/dd20c28a2515a46a1e9c632ae23826cdc9b1969c))

## [1.22.28](https://github.com/hyperi-io/dfe-engine/compare/v1.22.27...v1.22.28) (2026-10-11)

### Bug Fixes

* assert the logged cause of redacted CH errors ([#819](https://github.com/hyperi-io/dfe-engine/issues/819)) ([09d7ac1](https://github.com/hyperi-io/dfe-engine/commit/09d7ac18906acceed7e05ba4681a51ad9a4aa0a7))
* clear vulture and override warnings, correct component comments ([#817](https://github.com/hyperi-io/dfe-engine/issues/817)) ([c3d82b6](https://github.com/hyperi-io/dfe-engine/commit/c3d82b614fa1d2c501ca2ad15f5d69038ab6d124))
* describe how an app opts into the pressure trigger ([#818](https://github.com/hyperi-io/dfe-engine/issues/818)) ([176c689](https://github.com/hyperi-io/dfe-engine/commit/176c6891b5a2c6e3d44a3524645a645f8544f61f))
* make the observability doc match the telemetry templates ([#822](https://github.com/hyperi-io/dfe-engine/issues/822)) ([455af76](https://github.com/hyperi-io/dfe-engine/commit/455af765a7fda5f29d7c6b83164b10d8b006a34c))
* move to scalo 2.31.8 ([#826](https://github.com/hyperi-io/dfe-engine/issues/826)) ([0f35c82](https://github.com/hyperi-io/dfe-engine/commit/0f35c82c9a8654a3555134dac6a6b9f01cccc20e))
* name integration containers by node id ([#820](https://github.com/hyperi-io/dfe-engine/issues/820)) ([014aaa7](https://github.com/hyperi-io/dfe-engine/commit/014aaa7ad43d1dd9cdf393dc598b94eced379734))
* name the telemetry template that sets the OTLP endpoint ([#821](https://github.com/hyperi-io/dfe-engine/issues/821)) ([91eea74](https://github.com/hyperi-io/dfe-engine/commit/91eea744b6b65e03cf57cfeb048ad50755dcfab0))
* refuse a blob in an object directory the clone does not use ([#824](https://github.com/hyperi-io/dfe-engine/issues/824)) ([989bd73](https://github.com/hyperi-io/dfe-engine/commit/989bd736dcde6fb7fd34094a99e33d05654213f2))
* refuse a return_to carrying a backslash or control character ([#825](https://github.com/hyperi-io/dfe-engine/issues/825)) ([0dd127b](https://github.com/hyperi-io/dfe-engine/commit/0dd127b1ed2b837bdd56efc2cd3263b7c1481a28))
* send a refused browser sign-in back to the console ([#823](https://github.com/hyperi-io/dfe-engine/issues/823)) ([0c53509](https://github.com/hyperi-io/dfe-engine/commit/0c53509b62754f4b8b8ad63c7ac510446faf574c)), closes [hyperi-io/dfe-ui#488](https://github.com/hyperi-io/dfe-ui/issues/488)

## [1.22.27](https://github.com/hyperi-io/dfe-engine/compare/v1.22.26...v1.22.27) (2026-10-11)

### Bug Fixes

* stop writing otelServiceName to app overlays ([#816](https://github.com/hyperi-io/dfe-engine/issues/816)) ([78156aa](https://github.com/hyperi-io/dfe-engine/commit/78156aaab36682c45eeff091d188b68b8d755f12))

## [1.22.26](https://github.com/hyperi-io/dfe-engine/compare/v1.22.25...v1.22.26) (2026-10-11)

### Bug Fixes

* guard OIDC group links, list groups once ([#814](https://github.com/hyperi-io/dfe-engine/issues/814)) ([bdfb886](https://github.com/hyperi-io/dfe-engine/commit/bdfb8863634e285bae15b833f657d4cb407564eb))

## [1.22.25](https://github.com/hyperi-io/dfe-engine/compare/v1.22.24...v1.22.25) (2026-10-11)

### Bug Fixes

* bind OIDC group links to their provider ([#813](https://github.com/hyperi-io/dfe-engine/issues/813)) ([b9286ec](https://github.com/hyperi-io/dfe-engine/commit/b9286ec2efbe0b9e8a46cb6e362d35bbfe22ded3))

## [1.22.24](https://github.com/hyperi-io/dfe-engine/compare/v1.22.23...v1.22.24) (2026-10-11)

### Bug Fixes

* admit an OIDC login only with a linked role ([#812](https://github.com/hyperi-io/dfe-engine/issues/812)) ([ac2b595](https://github.com/hyperi-io/dfe-engine/commit/ac2b5957b8538de5a0a4116c4a16b8cce72ba88b))

## [1.22.23](https://github.com/hyperi-io/dfe-engine/compare/v1.22.22...v1.22.23) (2026-10-11)

### Bug Fixes

* rebuild on scalo 2.31.6 ([d3d0ed8](https://github.com/hyperi-io/dfe-engine/commit/d3d0ed8aa3b5d31c318799fc632371040af40c56))

## [1.22.22](https://github.com/hyperi-io/dfe-engine/compare/v1.22.21...v1.22.22) (2026-10-11)

### Bug Fixes

* refuse an unbootable admin password rotation ([#810](https://github.com/hyperi-io/dfe-engine/issues/810)) ([0d2e603](https://github.com/hyperi-io/dfe-engine/commit/0d2e60328d020c17a085c3abf79b9fd9ccb3c9c3))

## [1.22.21](https://github.com/hyperi-io/dfe-engine/compare/v1.22.20...v1.22.21) (2026-10-11)

### Bug Fixes

* give the test FerretDB three minutes to start and log why it did not ([#805](https://github.com/hyperi-io/dfe-engine/issues/805)) ([b3df989](https://github.com/hyperi-io/dfe-engine/commit/b3df98995b91ae34285e2e4a194e616306c613ab))
* keep dulwich's gc out of gitops requests ([#807](https://github.com/hyperi-io/dfe-engine/issues/807)) ([b4f9168](https://github.com/hyperi-io/dfe-engine/commit/b4f9168f54c3c86ed5ee962a8d1d84c2a1c1aba8))
* publish name rules, stop stale secret reads ([#809](https://github.com/hyperi-io/dfe-engine/issues/809)) ([2d0f199](https://github.com/hyperi-io/dfe-engine/commit/2d0f199d7575ef6f48dfd8468a8857d296fcd78e))
* report OIDC credential states truthfully ([#806](https://github.com/hyperi-io/dfe-engine/issues/806)) ([840b5aa](https://github.com/hyperi-io/dfe-engine/commit/840b5aa5aea7b2d83fd6f2c7c8a3cf754826e74a))
* take every name rule from one module ([#808](https://github.com/hyperi-io/dfe-engine/issues/808)) ([7f5b758](https://github.com/hyperi-io/dfe-engine/commit/7f5b7582b8f1071e40efe6450765246c264bb414))

## [1.22.20](https://github.com/hyperi-io/dfe-engine/compare/v1.22.19...v1.22.20) (2026-10-10)

### Bug Fixes

* blame a refused Google or Entra credential ([#804](https://github.com/hyperi-io/dfe-engine/issues/804)) ([8928833](https://github.com/hyperi-io/dfe-engine/commit/892883323fc773fe1a0fe6b0e25c354716b77731))
* close the leftovers from the name validation and IdP error work ([#801](https://github.com/hyperi-io/dfe-engine/issues/801)) ([b7c6f2a](https://github.com/hyperi-io/dfe-engine/commit/b7c6f2a34a577f78724c2af974e57fd5857482c8))
* fail a group sync whose credential is set but gives no access, and settle the TLS reset flake ([#803](https://github.com/hyperi-io/dfe-engine/issues/803)) ([a072831](https://github.com/hyperi-io/dfe-engine/commit/a07283103840853be75a1f19e89049ea135a2b43))
* keep dulwich's full repack off the write path ([#802](https://github.com/hyperi-io/dfe-engine/issues/802)) ([1646b90](https://github.com/hyperi-io/dfe-engine/commit/1646b908d7391dbb3d09bad7c46241a33558f9f0))

## [1.22.19](https://github.com/hyperi-io/dfe-engine/compare/v1.22.18...v1.22.19) (2026-10-10)

### Bug Fixes

* close the name validation holes ([#800](https://github.com/hyperi-io/dfe-engine/issues/800)) ([29c6902](https://github.com/hyperi-io/dfe-engine/commit/29c6902183749993b106c2e7666592741ed52cd8))
* fail a group sync on a bad listing and log IdP errors by class ([#799](https://github.com/hyperi-io/dfe-engine/issues/799)) ([8afd230](https://github.com/hyperi-io/dfe-engine/commit/8afd2309a639cd58ee0bdad9aed9c90c1665b599))
* keep user identifiers out of IdP error logs and answers ([#798](https://github.com/hyperi-io/dfe-engine/issues/798)) ([007624c](https://github.com/hyperi-io/dfe-engine/commit/007624ca8d9e404f00b122de63f7e72d137e71db))
* live Google group test mints its own user token ([#795](https://github.com/hyperi-io/dfe-engine/issues/795)) ([55374d5](https://github.com/hyperi-io/dfe-engine/commit/55374d500952a6b64ac65dace8099b607ce455f1))
* remove the stale hand-written engine chart ([#797](https://github.com/hyperi-io/dfe-engine/issues/797)) ([b185d66](https://github.com/hyperi-io/dfe-engine/commit/b185d6669ea54d08ae4c037b8ee1945f7a19270d))
* retire the Google live test the delegation test supersedes ([#796](https://github.com/hyperi-io/dfe-engine/issues/796)) ([4f6b668](https://github.com/hyperi-io/dfe-engine/commit/4f6b6688291a57f50295d87eae3baf6fc88ecdf3))
* stop the test reconcile thread leak, keep schema apply running ([#794](https://github.com/hyperi-io/dfe-engine/issues/794)) ([d59b446](https://github.com/hyperi-io/dfe-engine/commit/d59b4465da3ba74e642129a643ab82e2acb2f0d5))
* **tests:** hold the loader contract to v1.18.47, the release 2.2.1 ships ([#791](https://github.com/hyperi-io/dfe-engine/issues/791)) ([bf9c38e](https://github.com/hyperi-io/dfe-engine/commit/bf9c38e683ed6b777d9a91409bcaa1661f89e467))

## [1.22.18](https://github.com/hyperi-io/dfe-engine/compare/v1.22.17...v1.22.18) (2026-10-10)

### Bug Fixes

* double-counted metrics and SCIM PATCH replace ([#790](https://github.com/hyperi-io/dfe-engine/issues/790)) ([e81d2cc](https://github.com/hyperi-io/dfe-engine/commit/e81d2cc3723175ab80944407391735156376972e))
* drop FastAPI OTLP export, audit SCIM writes ([#789](https://github.com/hyperi-io/dfe-engine/issues/789)) ([8d254f4](https://github.com/hyperi-io/dfe-engine/commit/8d254f4da7923594a5abfc3eb25676d119fea706))
* keep backend error text out of API responses ([#786](https://github.com/hyperi-io/dfe-engine/issues/786)) ([2d11e06](https://github.com/hyperi-io/dfe-engine/commit/2d11e06ced4f8089d3ea711d9789dd48779d9de5))
* role grants, admin audit and OIDC settings ([#787](https://github.com/hyperi-io/dfe-engine/issues/787)) ([e8f98c7](https://github.com/hyperi-io/dfe-engine/commit/e8f98c71515340b6e958b7bba181c8c9c0e9706e))

## [1.22.17](https://github.com/hyperi-io/dfe-engine/compare/v1.22.16...v1.22.17) (2026-10-10)

### Bug Fixes

* contain store paths and make regexes linear ([#782](https://github.com/hyperi-io/dfe-engine/issues/782)) ([9242c30](https://github.com/hyperi-io/dfe-engine/commit/9242c30e747a45bde7b6ca7d37462c50133aaf4b))
* default OIDC scopes by type and read Google groups as the user ([#780](https://github.com/hyperi-io/dfe-engine/issues/780)) ([3211249](https://github.com/hyperi-io/dfe-engine/commit/3211249f267b4eb872e13b9ccd43b72168e719d5))
* keep hunt files inside the hunts directory ([#784](https://github.com/hyperi-io/dfe-engine/issues/784)) ([127bea2](https://github.com/hyperi-io/dfe-engine/commit/127bea216af8a6cf5c10fe925f2bc9f6791d8d2f))
* read Entra overage groups with the user's own token first ([#781](https://github.com/hyperi-io/dfe-engine/issues/781)) ([edec333](https://github.com/hyperi-io/dfe-engine/commit/edec33366cd2d1161283d6893123254aca050ebe))

## [1.22.15](https://github.com/hyperi-io/dfe-engine/compare/v1.22.14...v1.22.15) (2026-10-09)

### Bug Fixes

* drop the bandit_exclude_tests key hyperi-ci no longer reads ([#774](https://github.com/hyperi-io/dfe-engine/issues/774)) ([8a648bc](https://github.com/hyperi-io/dfe-engine/commit/8a648bcea8b904da13758331724ad55f5622503f))
* drop the build.type key hyperi-ci no longer reads ([#772](https://github.com/hyperi-io/dfe-engine/issues/772)) ([cb9c71c](https://github.com/hyperi-io/dfe-engine/commit/cb9c71c65ade368403558d0dee18713ceb3de5d5))
* mark the ServiceApp hooks for vulture and shut the black hole down before close ([#777](https://github.com/hyperi-io/dfe-engine/issues/777)) ([ebe129a](https://github.com/hyperi-io/dfe-engine/commit/ebe129a82be34fe913f6c9b4af99ae0dded3e94f))
* oidc delete user soft delete to revoke access persist data ([#775](https://github.com/hyperi-io/dfe-engine/issues/775)) ([23c99cc](https://github.com/hyperi-io/dfe-engine/commit/23c99cca89c504c1e6ac9e1c10cdcccd00b6753a))
* publish a schema v4 thin chart for dfe-engine ([#776](https://github.com/hyperi-io/dfe-engine/issues/776)) ([5c3f2b9](https://github.com/hyperi-io/dfe-engine/commit/5c3f2b9c56955bfb1c327714537baada38666419))
* source tweaks ([#771](https://github.com/hyperi-io/dfe-engine/issues/771)) ([33bbb3d](https://github.com/hyperi-io/dfe-engine/commit/33bbb3d460b0526d77b2df9f78d1005762e542da))

## [1.22.14](https://github.com/hyperi-io/dfe-engine/compare/v1.22.13...v1.22.14) (2026-10-06)

### Bug Fixes

* apply defaults changes the deployed tables, and drift reads them ([#753](https://github.com/hyperi-io/dfe-engine/issues/753)) ([6b90549](https://github.com/hyperi-io/dfe-engine/commit/6b90549ac75fa8b4e9e87319e40161b1306f23ad))

## [1.22.13](https://github.com/hyperi-io/dfe-engine/compare/v1.22.12...v1.22.13) (2026-10-06)

### Bug Fixes

* **deps:** add httpx2 so authlib stops warning on every start ([#751](https://github.com/hyperi-io/dfe-engine/issues/751)) ([4bda0e9](https://github.com/hyperi-io/dfe-engine/commit/4bda0e9bbe52724adf098ab01331afe30a507378))
* source-list-surface-table-type-for-current ([#749](https://github.com/hyperi-io/dfe-engine/issues/749)) ([970bd95](https://github.com/hyperi-io/dfe-engine/commit/970bd95b44163628d198aa525dc89960b9513853))

## [1.22.12](https://github.com/hyperi-io/dfe-engine/compare/v1.22.11...v1.22.12) (2026-10-06)

### Bug Fixes

* add env.e2e.example to source control - correct the default table name env ([#740](https://github.com/hyperi-io/dfe-engine/issues/740)) ([20acc1c](https://github.com/hyperi-io/dfe-engine/commit/20acc1c2e260f44db4b42b7363cdee6e1d755607))
* **api:** call it Search in the messages the console shows ([#679](https://github.com/hyperi-io/dfe-engine/issues/679)) ([ab8b91c](https://github.com/hyperi-io/dfe-engine/commit/ab8b91c661504f279e4112711536d2f9c0bde018)), closes [#668](https://github.com/hyperi-io/dfe-engine/issues/668)
* **appmgmt:** nest a keyed fetcher family under the source's name ([#733](https://github.com/hyperi-io/dfe-engine/issues/733)) ([7583c0d](https://github.com/hyperi-io/dfe-engine/commit/7583c0dbb2faf8065d4c65d44169cf752349a049)), closes [hyperi-io/dfe-infra#352](https://github.com/hyperi-io/dfe-infra/issues/352)
* **appmgmt:** the engine is not KEDA-scaled ([#713](https://github.com/hyperi-io/dfe-engine/issues/713)) ([c1024c7](https://github.com/hyperi-io/dfe-engine/commit/c1024c72349a999a1777215a7b5b7f5d293bb6a4))
* **apps:** dry run reads the sampler's lines from its dict result ([#707](https://github.com/hyperi-io/dfe-engine/issues/707)) ([1fe6552](https://github.com/hyperi-io/dfe-engine/commit/1fe6552112a91467f99966b49e5dba78551fe09f))
* **backing-services:** refuse a revert that shrinks a member count ([#714](https://github.com/hyperi-io/dfe-engine/issues/714)) ([f31a19a](https://github.com/hyperi-io/dfe-engine/commit/f31a19ae4a768363bc041408d0e5e28f4feea7a2))
* cap a refreshed token at the session's end, quote projection names ([#696](https://github.com/hyperi-io/dfe-engine/issues/696)) ([bca5994](https://github.com/hyperi-io/dfe-engine/commit/bca599461cf2edc653f19a5acb0bfdea3245ffe3))
* **catalogue:** build a catalogue source's table on ECS, not the vendor's raw shape ([#719](https://github.com/hyperi-io/dfe-engine/issues/719)) ([ac1fc46](https://github.com/hyperi-io/dfe-engine/commit/ac1fc46a8c8ce1e5ace9888c22c4a87856f2154b))
* check action-written rule conditions and default sigma views to the data database ([#730](https://github.com/hyperi-io/dfe-engine/issues/730)) ([994f1c2](https://github.com/hyperi-io/dfe-engine/commit/994f1c29ef9227abedd6ef9b412181e9fe5217d3))
* **ci:** mint the dfe-ui sync token from the CI GitHub App ([#746](https://github.com/hyperi-io/dfe-engine/issues/746)) ([59012cb](https://github.com/hyperi-io/dfe-engine/commit/59012cb485f7186eb4f3982355ee556509dda3f9))
* clear SAST, Dockerfile and doc lint warnings ([#699](https://github.com/hyperi-io/dfe-engine/issues/699)) ([64a0cd8](https://github.com/hyperi-io/dfe-engine/commit/64a0cd8b68237b7600cc6b260797a1f5ce3b5fb6))
* close the hunt source and direct-query gaps ([#729](https://github.com/hyperi-io/dfe-engine/issues/729)) ([df33fc7](https://github.com/hyperi-io/dfe-engine/commit/df33fc727e791a7df58c73210593018ab245beac)), closes [#724](https://github.com/hyperi-io/dfe-engine/issues/724)
* **deps:** move pymongo to 4.18.2 and werkzeug to 3.1.9 for open CVEs ([#747](https://github.com/hyperi-io/dfe-engine/issues/747)) ([4ea6552](https://github.com/hyperi-io/dfe-engine/commit/4ea6552660bc1adbc11cb199084239c14b269b5e))
* describe where a keyed fetcher family lands in the source model ([#734](https://github.com/hyperi-io/dfe-engine/issues/734)) ([d7bf9af](https://github.com/hyperi-io/dfe-engine/commit/d7bf9af915adb8bc2ad44fe8f5e23d7e41e84cea))
* drop a dead CI script and clear the remaining whitespace notices ([#721](https://github.com/hyperi-io/dfe-engine/issues/721)) ([663c8de](https://github.com/hyperi-io/dfe-engine/commit/663c8de907a57e5ea6722497b8985f668e170269)), closes [#720](https://github.com/hyperi-io/dfe-engine/issues/720)
* dry run samples recent rows, one org resolver ([#726](https://github.com/hyperi-io/dfe-engine/issues/726)) ([092a8e8](https://github.com/hyperi-io/dfe-engine/commit/092a8e851b5fd6b4f276ce75f125762a6ce6deaa))
* four small engine defects from the clean-state sweep ([#732](https://github.com/hyperi-io/dfe-engine/issues/732)) ([86a435d](https://github.com/hyperi-io/dfe-engine/commit/86a435d66b270b0a5f9e92966f35c158c59bd946)), closes [#141](https://github.com/hyperi-io/dfe-engine/issues/141) [#376](https://github.com/hyperi-io/dfe-engine/issues/376) [#600](https://github.com/hyperi-io/dfe-engine/issues/600) [#141](https://github.com/hyperi-io/dfe-engine/issues/141) [#376](https://github.com/hyperi-io/dfe-engine/issues/376) [#600](https://github.com/hyperi-io/dfe-engine/issues/600) [#429](https://github.com/hyperi-io/dfe-engine/issues/429)
* give the capped keyset view a unique sort so its first page is stable ([#735](https://github.com/hyperi-io/dfe-engine/issues/735)) ([36a147e](https://github.com/hyperi-io/dfe-engine/commit/36a147e4059a805891d5f98b36a24be06d1f02f4))
* **governance:** a kept lock needs no override ([#712](https://github.com/hyperi-io/dfe-engine/issues/712)) ([fcbf6d9](https://github.com/hyperi-io/dfe-engine/commit/fcbf6d91edf2a3ad7a4d7c652279db9f15f71e90))
* **governance:** check the value rules against the resulting document ([#706](https://github.com/hyperi-io/dfe-engine/issues/706)) ([73d413b](https://github.com/hyperi-io/dfe-engine/commit/73d413b2e1f2300fbd1bca9d2cd839e844514fd0))
* **governance:** refuse only what a write adds ([#710](https://github.com/hyperi-io/dfe-engine/issues/710)) ([29ef4c7](https://github.com/hyperi-io/dfe-engine/commit/29ef4c716dbb2cf1ec7c93ed043947af79f356a4))
* **governance:** refuse writes that reach a lock ([#703](https://github.com/hyperi-io/dfe-engine/issues/703)) ([43ff276](https://github.com/hyperi-io/dfe-engine/commit/43ff2763078c02d3a0a1b6d527768befc534b9f7))
* **governance:** the break-glass warning checks the resulting document ([#708](https://github.com/hyperi-io/dfe-engine/issues/708)) ([a000eee](https://github.com/hyperi-io/dfe-engine/commit/a000eeef86be63b837e5a1e7f95b05506bd9c4d0)), closes [#706](https://github.com/hyperi-io/dfe-engine/issues/706)
* **governance:** validate every leaf of a map write ([#704](https://github.com/hyperi-io/dfe-engine/issues/704)) ([ddd72b9](https://github.com/hyperi-io/dfe-engine/commit/ddd72b969aaf0efb55788f71e5f147f6432e6608))
* hold scoped roles to their orgs' tenant ids ([#725](https://github.com/hyperi-io/dfe-engine/issues/725)) ([691a0ac](https://github.com/hyperi-io/dfe-engine/commit/691a0acab26eec72fb8cf9d7e2aff292eba94733))
* hunt sources name only a table, and a direct query is guarded ([#727](https://github.com/hyperi-io/dfe-engine/issues/727)) ([28d9e08](https://github.com/hyperi-io/dfe-engine/commit/28d9e0805de584253d189d84d50a7b1c9956eb0b))
* hunt targets name only a table, and in() after MOD is refused ([#724](https://github.com/hyperi-io/dfe-engine/issues/724)) ([2199274](https://github.com/hyperi-io/dfe-engine/commit/2199274366ab20e8b48cad7facc2d852aceec044))
* hunts and views run as least-privilege users ([#737](https://github.com/hyperi-io/dfe-engine/issues/737)) ([9715197](https://github.com/hyperi-io/dfe-engine/commit/97151971d23eb5200cab629e64ba9bfb5d8a29ec))
* **hunts:** refuse rule names that leave the rules directory ([#701](https://github.com/hyperi-io/dfe-engine/issues/701)) ([a659656](https://github.com/hyperi-io/dfe-engine/commit/a659656df4b2c13fdf9600f074fd2ac67b95b93c))
* **hunts:** refuse the in() call form in rule SQL ([#718](https://github.com/hyperi-io/dfe-engine/issues/718)) ([660e83c](https://github.com/hyperi-io/dfe-engine/commit/660e83c06738a357a69d269953b9c29b38fb2882))
* **hunts:** rule and schema SQL may not read outside the row or call out ([#715](https://github.com/hyperi-io/dfe-engine/issues/715)) ([352e688](https://github.com/hyperi-io/dfe-engine/commit/352e688b114f48b202abf7710c88b30f8cdea9d4))
* **hunts:** validate the rule file the runner reads ([#717](https://github.com/hyperi-io/dfe-engine/issues/717)) ([e8bcf9c](https://github.com/hyperi-io/dfe-engine/commit/e8bcf9c68804cea0009d13e6236e3a8f0f73fc5a))
* keep sample scope on the task record ([#720](https://github.com/hyperi-io/dfe-engine/issues/720)) ([c1c3a57](https://github.com/hyperi-io/dfe-engine/commit/c1c3a57c1d5ae40f66998118652cdf69b63cea72))
* list and get resolve a derived schema from both roots ([#723](https://github.com/hyperi-io/dfe-engine/issues/723)) ([6e6a116](https://github.com/hyperi-io/dfe-engine/commit/6e6a1167db02ea1f6b2b84a3d420a2ebc94153cb))
* mark the three placeholder credentials for S105 ([#745](https://github.com/hyperi-io/dfe-engine/issues/745)) ([649db84](https://github.com/hyperi-io/dfe-engine/commit/649db84c9dcf05902a5b94f7cf16a9efd1ebf0eb))
* **oidc:** enforce per-type provider fields ([#685](https://github.com/hyperi-io/dfe-engine/issues/685)) ([7b9d5d0](https://github.com/hyperi-io/dfe-engine/commit/7b9d5d02626abe0a1c32add484276a368004f5dd)), closes [#651](https://github.com/hyperi-io/dfe-engine/issues/651)
* **oidc:** sync api-mode groups on their interval ([#687](https://github.com/hyperi-io/dfe-engine/issues/687)) ([8e31201](https://github.com/hyperi-io/dfe-engine/commit/8e31201189b498abb141b926d548054304d4132a)), closes [#651](https://github.com/hyperi-io/dfe-engine/issues/651)
* one clock read for an OIDC login token ([#697](https://github.com/hyperi-io/dfe-engine/issues/697)) ([43d644b](https://github.com/hyperi-io/dfe-engine/commit/43d644bc451748e2f3561338eb88566567e8603c)), closes [#696](https://github.com/hyperi-io/dfe-engine/issues/696)
* one scalo logger init for the engine's console scripts ([#693](https://github.com/hyperi-io/dfe-engine/issues/693)) ([4c79c43](https://github.com/hyperi-io/dfe-engine/commit/4c79c4376f4cbefe8779eda97e85147b5bca1822))
* point the chart's registry comment at the deployment contract ([#694](https://github.com/hyperi-io/dfe-engine/issues/694)) ([4dee8a6](https://github.com/hyperi-io/dfe-engine/commit/4dee8a6baefdc982a720a7adcb6cca51a32ae44e))
* **query:** bind the keyset cursor and harden SQL edges ([#682](https://github.com/hyperi-io/dfe-engine/issues/682)) ([55ba34f](https://github.com/hyperi-io/dfe-engine/commit/55ba34fba49340a88474d8f9fc52a81fd75b6ee8))
* rebuild for GA on scalo 2.31.1 and dfe-schemas 0.2.9 ([#743](https://github.com/hyperi-io/dfe-engine/issues/743)) ([3d44a52](https://github.com/hyperi-io/dfe-engine/commit/3d44a52ccac92842d8f132ae85df01f06a33bff4)), closes [#480](https://github.com/hyperi-io/dfe-engine/issues/480)
* refuse an org whose name or tenant id collides with another org ([#728](https://github.com/hyperi-io/dfe-engine/issues/728)) ([1df4545](https://github.com/hyperi-io/dfe-engine/commit/1df45453652a789f1f889f446658f007a7505630))
* remove the deployments and service-surfaces registries ([#742](https://github.com/hyperi-io/dfe-engine/issues/742)) ([3418a6d](https://github.com/hyperi-io/dfe-engine/commit/3418a6d8ee8685bd9e4fec5ab9e74bf0aa3d5250)), closes [#482](https://github.com/hyperi-io/dfe-engine/issues/482)
* require auth on the client config route ([#674](https://github.com/hyperi-io/dfe-engine/issues/674)) ([#676](https://github.com/hyperi-io/dfe-engine/issues/676)) ([9437942](https://github.com/hyperi-io/dfe-engine/commit/9437942d0b13daa49d83534e86deba2db78ef998))
* retry a failed startup CH reconcile ([#739](https://github.com/hyperi-io/dfe-engine/issues/739)) ([7c668bd](https://github.com/hyperi-io/dfe-engine/commit/7c668bdbcc9397220424a1c00542e99baa41658c))
* **sampler:** a filter may not name another table ([#709](https://github.com/hyperi-io/dfe-engine/issues/709)) ([c14025a](https://github.com/hyperi-io/dfe-engine/commit/c14025a4de459548c0df9de5f0ee1b1632ca923c))
* **sampler:** a filter may not send rows to another service ([#711](https://github.com/hyperi-io/dfe-engine/issues/711)) ([7b596ff](https://github.com/hyperi-io/dfe-engine/commit/7b596ff718dbe3bdb14ec0e7bf215c2d4b2f9d6d))
* **sampler:** accept one predicate, read read-only ([#705](https://github.com/hyperi-io/dfe-engine/issues/705)) ([2e8e3dc](https://github.com/hyperi-io/dfe-engine/commit/2e8e3dc834eff782083b8087b58fa77fa6dec0da))
* **sampler:** bind non-platform callers to their own orgs ([#716](https://github.com/hyperi-io/dfe-engine/issues/716)) ([9779c5c](https://github.com/hyperi-io/dfe-engine/commit/9779c5cb47cac7926e382ed6177a36d2bc974a6a))
* **schema:** bind the database name in the engine probe ([#681](https://github.com/hyperi-io/dfe-engine/issues/681)) ([cef8505](https://github.com/hyperi-io/dfe-engine/commit/cef8505f3a8c9a40a2cf27cd43ed846c537aba53))
* **schema:** quote index names taken from dotted columns ([#695](https://github.com/hyperi-io/dfe-engine/issues/695)) ([638a46f](https://github.com/hyperi-io/dfe-engine/commit/638a46fccd8b6e81d39b2cf86ea9d92c7da42006))
* set defaults endpoint ([#700](https://github.com/hyperi-io/dfe-engine/issues/700)) ([8f451bf](https://github.com/hyperi-io/dfe-engine/commit/8f451bf3aa9f9a41972559530d3006a7a3648daf))
* set up scalo's logger in two engine CLIs ([#692](https://github.com/hyperi-io/dfe-engine/issues/692)) ([d862f9b](https://github.com/hyperi-io/dfe-engine/commit/d862f9b2e3d0f54ef064d06a46375655fbdca5b5))
* **sigma:** correct the source mapper docstrings ([#686](https://github.com/hyperi-io/dfe-engine/issues/686)) ([5283e77](https://github.com/hyperi-io/dfe-engine/commit/5283e77a5042ed76bfffff411e6855eb0aaa3fad)), closes [#683](https://github.com/hyperi-io/dfe-engine/issues/683)
* **sigma:** default generate_all_sigma_views to the data database ([#731](https://github.com/hyperi-io/dfe-engine/issues/731)) ([84ace90](https://github.com/hyperi-io/dfe-engine/commit/84ace90bb5b4136a10931c0f1c3edd9092da57fd))
* **sigma:** key the bool value render on SigmaBool.boolean ([#684](https://github.com/hyperi-io/dfe-engine/issues/684)) ([af64829](https://github.com/hyperi-io/dfe-engine/commit/af64829aba4ed2e4da4300b0896b97701584bc45)), closes [#683](https://github.com/hyperi-io/dfe-engine/issues/683)
* **sigma:** remove the unquoted alert-insert path ([#683](https://github.com/hyperi-io/dfe-engine/issues/683)) ([ebc88b1](https://github.com/hyperi-io/dfe-engine/commit/ebc88b1b7962e04ddc7ca299a82ff75e2e0003c6))
* size max_query_size to wide schema DDL ([#738](https://github.com/hyperi-io/dfe-engine/issues/738)) ([0d142c2](https://github.com/hyperi-io/dfe-engine/commit/0d142c208fd30af2f835fbd0c794f4e8d1632cda))
* take catalogue schema layers from the manifest ([#722](https://github.com/hyperi-io/dfe-engine/issues/722)) ([d085d11](https://github.com/hyperi-io/dfe-engine/commit/d085d1121d0cae1ffebce4016c3ba95987833cfe))
* take urllib3 2.8.0 and make pip-audit block again ([#677](https://github.com/hyperi-io/dfe-engine/issues/677)) ([9668355](https://github.com/hyperi-io/dfe-engine/commit/96683554004b28501731c26646cf58df16ae8824))
* **tests:** stop the suite leaving temp dirs behind ([#702](https://github.com/hyperi-io/dfe-engine/issues/702)) ([7d99a80](https://github.com/hyperi-io/dfe-engine/commit/7d99a8017dfceaab6256066348047deb30963818))
* **tests:** stop TLS bridge tests leaking env ([#675](https://github.com/hyperi-io/dfe-engine/issues/675)) ([3c4c95f](https://github.com/hyperi-io/dfe-engine/commit/3c4c95fa0ae014dc52525e59e9272a75c96c4cc0))
* triage 59 of 62 ruff security findings ([#698](https://github.com/hyperi-io/dfe-engine/issues/698)) ([c85a952](https://github.com/hyperi-io/dfe-engine/commit/c85a952f2e7147071f8bb87601afac143f77e666))
* use placeholder hosts in the e2e env example ([#744](https://github.com/hyperi-io/dfe-engine/issues/744)) ([e97b999](https://github.com/hyperi-io/dfe-engine/commit/e97b9997e359f5524a2b4f840570a910c8d0361b))

## [1.22.11](https://github.com/hyperi-io/dfe-engine/compare/v1.22.10...v1.22.11) (2026-09-30)

### Bug Fixes

* **api:** declare 401 and 403 on guarded routes ([#611](https://github.com/hyperi-io/dfe-engine/issues/611)) ([d552875](https://github.com/hyperi-io/dfe-engine/commit/d552875fda51670836a94faeef52a662c0b8b213)), closes [#604](https://github.com/hyperi-io/dfe-engine/issues/604) [#604](https://github.com/hyperi-io/dfe-engine/issues/604)
* **api:** describe a rule's SQL as the full query it has to be ([#621](https://github.com/hyperi-io/dfe-engine/issues/621)) ([12ce4e1](https://github.com/hyperi-io/dfe-engine/commit/12ce4e1e208af1b0b849d2d83a71ffe72f900dae))
* **api:** list the admin UIs this deployment runs ([#598](https://github.com/hyperi-io/dfe-engine/issues/598)) ([0f78e94](https://github.com/hyperi-io/dfe-engine/commit/0f78e94593f8442a23256a200fad9da8bdc6b936)), closes [#594](https://github.com/hyperi-io/dfe-engine/issues/594)
* **api:** prove promote-field refuses the main landing source ([#623](https://github.com/hyperi-io/dfe-engine/issues/623)) ([9c6bca1](https://github.com/hyperi-io/dfe-engine/commit/9c6bca1b79badd7caecb9ec3b0159bc6012ce08d))
* **appmgmt:** create empty file-set dirs, and prune a deleted instance's env file ([#593](https://github.com/hyperi-io/dfe-engine/issues/593)) ([4a8af48](https://github.com/hyperi-io/dfe-engine/commit/4a8af48b546a0a7465cf621dc1726e6d364cf888))
* **appmgmt:** engine status page metrics on scalo 2.30.7 ([#660](https://github.com/hyperi-io/dfe-engine/issues/660)) ([7a61ee8](https://github.com/hyperi-io/dfe-engine/commit/7a61ee867d27b1999e9905d20c7e18f0502e266f))
* **appmgmt:** judge a masked write at its holder, one mapping deep ([#648](https://github.com/hyperi-io/dfe-engine/issues/648)) ([c354eee](https://github.com/hyperi-io/dfe-engine/commit/c354eee6e9f3b1d8f7e32696c7cec9d4f3872ad5)), closes [#578](https://github.com/hyperi-io/dfe-engine/issues/578) [#562](https://github.com/hyperi-io/dfe-engine/issues/562) [#581](https://github.com/hyperi-io/dfe-engine/issues/581) [#562](https://github.com/hyperi-io/dfe-engine/issues/562)
* **appmgmt:** let the overlay own sink.endpoint ([#612](https://github.com/hyperi-io/dfe-engine/issues/612)) ([ef3a959](https://github.com/hyperi-io/dfe-engine/commit/ef3a959caa077fdb29b973e022f23e97a9cce782)), closes [#429](https://github.com/hyperi-io/dfe-engine/issues/429)
* **appmgmt:** read uptime from start_time_seconds ([#659](https://github.com/hyperi-io/dfe-engine/issues/659)) ([8949df0](https://github.com/hyperi-io/dfe-engine/commit/8949df08b45c31727994a48f4e32f911e9ebcfd2))
* **appmgmt:** report an app's display name ([#668](https://github.com/hyperi-io/dfe-engine/issues/668)) ([10f4acc](https://github.com/hyperi-io/dfe-engine/commit/10f4acc00ee13ce279fdeb355958da49b22b4f22))
* **appmgmt:** report stack-wide apps by bare name ([#657](https://github.com/hyperi-io/dfe-engine/issues/657)) ([393de74](https://github.com/hyperi-io/dfe-engine/commit/393de74f52a24d9c9cd48929a8ab92d8b35c32a3))
* **appmgmt:** restart hints for startup-bound keys ([#579](https://github.com/hyperi-io/dfe-engine/issues/579)) ([445f6b3](https://github.com/hyperi-io/dfe-engine/commit/445f6b33c8343f76f50486d042d9b5bf0b0b5227)), closes [#567](https://github.com/hyperi-io/dfe-engine/issues/567)
* **apps:** say a transform exists only while bound ([#655](https://github.com/hyperi-io/dfe-engine/issues/655)) ([405f868](https://github.com/hyperi-io/dfe-engine/commit/405f868afe50e30f99a7d0b32b9aa73f041008f4)), closes [hyperi-io/dfe-infra#413](https://github.com/hyperi-io/dfe-infra/issues/413)
* audit the caller behind trusted proxies, not a forged hop ([#671](https://github.com/hyperi-io/dfe-engine/issues/671)) ([cc8c371](https://github.com/hyperi-io/dfe-engine/commit/cc8c3714149112a6836ca1c5dbc37c80bda6f5cd))
* **auth:** account and key routes need the roles a group grants ([#608](https://github.com/hyperi-io/dfe-engine/issues/608)) ([5b5a089](https://github.com/hyperi-io/dfe-engine/commit/5b5a08984dfcf36db2420a2c158172532db0b4fe))
* **auth:** an IdP group no longer takes a local group by name ([#635](https://github.com/hyperi-io/dfe-engine/issues/635)) ([7371ad1](https://github.com/hyperi-io/dfe-engine/commit/7371ad12bd58c568de08b22de1e3bfc23b4c6bdc)), closes [#602](https://github.com/hyperi-io/dfe-engine/issues/602)
* **auth:** atomic account create, held groups only ([#610](https://github.com/hyperi-io/dfe-engine/issues/610)) ([a7bf5c3](https://github.com/hyperi-io/dfe-engine/commit/a7bf5c3df5cb3b46bf0f56cd32566be480e44ed6))
* **auth:** bind a JIT account to one IdP subject ([#584](https://github.com/hyperi-io/dfe-engine/issues/584)) ([8451b2c](https://github.com/hyperi-io/dfe-engine/commit/8451b2c9feea84b957f30d96c2d2411b20170970))
* **auth:** check a store name wherever it is joined onto a path ([#583](https://github.com/hyperi-io/dfe-engine/issues/583)) ([0bf8e39](https://github.com/hyperi-io/dfe-engine/commit/0bf8e39334c7d58d496ccd78eaacc4824ae48275))
* **auth:** compute a session's roles and org access from the account it binds to ([#591](https://github.com/hyperi-io/dfe-engine/issues/591)) ([0047a35](https://github.com/hyperi-io/dfe-engine/commit/0047a3576663d442ac2ed026f4aab2414f67a3b1))
* **auth:** harden JIT, OIDC sync and group reads ([#601](https://github.com/hyperi-io/dfe-engine/issues/601)) ([01a7d22](https://github.com/hyperi-io/dfe-engine/commit/01a7d2221db2608dc333f66738135ff1c4b1abb4)), closes [#591](https://github.com/hyperi-io/dfe-engine/issues/591)
* **auth:** joining a group needs the roles it grants ([#605](https://github.com/hyperi-io/dfe-engine/issues/605)) ([ca653ab](https://github.com/hyperi-io/dfe-engine/commit/ca653ab0a940666fef6accb6fe476a370e6707c7))
* **auth:** refuse a login whose JIT account cannot be made ([#588](https://github.com/hyperi-io/dfe-engine/issues/588)) ([5dd02ae](https://github.com/hyperi-io/dfe-engine/commit/5dd02ae4167f5578d11ba4801582f0e5ed894350))
* **auth:** the document store keeps a group's provider ids ([#606](https://github.com/hyperi-io/dfe-engine/issues/606)) ([3e57169](https://github.com/hyperi-io/dfe-engine/commit/3e57169d41c2f468a50e18d68cb720ea78431b28))
* **ch-rbac:** reconcile after org and group writes ([#577](https://github.com/hyperi-io/dfe-engine/issues/577)) ([c487597](https://github.com/hyperi-io/dfe-engine/commit/c4875973331004112ad1b274683ff50f8b6ce208))
* **ci:** give the tests a token for their GitHub reads ([#639](https://github.com/hyperi-io/dfe-engine/issues/639)) ([e0d9810](https://github.com/hyperi-io/dfe-engine/commit/e0d9810868ac9e2497c38e370d0585f5463e3229))
* **ci:** stamp the openapi spec at release, and keep live tests out of the full tier ([#595](https://github.com/hyperi-io/dfe-engine/issues/595)) ([f4f80c6](https://github.com/hyperi-io/dfe-engine/commit/f4f80c687f87b15b038e4032e4c52ec665af6881))
* **clickhouse:** give the manager a public close, drop the dead metrics class ([#656](https://github.com/hyperi-io/dfe-engine/issues/656)) ([812af7b](https://github.com/hyperi-io/dfe-engine/commit/812af7bd89b2ad8b9606310668bd9c8294b58432))
* delete the dead gitops artifacts and helm ([#642](https://github.com/hyperi-io/dfe-engine/issues/642)) ([b11a92c](https://github.com/hyperi-io/dfe-engine/commit/b11a92cafb99c25b8acfb2803268d24ccf2b72d5))
* delete the dead helm compiler, lists replace ([#637](https://github.com/hyperi-io/dfe-engine/issues/637)) ([5b69d3d](https://github.com/hyperi-io/dfe-engine/commit/5b69d3dc49b2c136d418838c97227e4df78bf88d))
* **e2e:** keep passwords and tokens out of pytest failure traces ([#597](https://github.com/hyperi-io/dfe-engine/issues/597)) ([997f3e4](https://github.com/hyperi-io/dfe-engine/commit/997f3e45c4b49c06adaa82ffd66d968c3e40e0f4))
* end sessions on logout, password change and access change ([#667](https://github.com/hyperi-io/dfe-engine/issues/667)) ([61a039d](https://github.com/hyperi-io/dfe-engine/commit/61a039d1761eab45565d83d0243eb3b2b02f5ac2))
* **gitops:** breaker for writes to a down forge ([#576](https://github.com/hyperi-io/dfe-engine/issues/576)) ([065c518](https://github.com/hyperi-io/dfe-engine/commit/065c51827d5a57c66114e62098ac43b419dd53a0)), closes [#566](https://github.com/hyperi-io/dfe-engine/issues/566)
* **gitops:** drop the dead Envoy OIDC values writer ([#614](https://github.com/hyperi-io/dfe-engine/issues/614)) ([793176e](https://github.com/hyperi-io/dfe-engine/commit/793176e5e98065fd1e80954bb3e25b6668aece8f))
* honour ClickHouse TLS settings in every clickhouse-connect client ([#673](https://github.com/hyperi-io/dfe-engine/issues/673)) ([e2fd38b](https://github.com/hyperi-io/dfe-engine/commit/e2fd38bb621f7aee4632a52e654fdae6d72268c2))
* **hunts:** cap the detections one rule writes per run ([#626](https://github.com/hyperi-io/dfe-engine/issues/626)) ([255387a](https://github.com/hyperi-io/dfe-engine/commit/255387abf0c28ab7b4cbf0339eb7b84def17b009))
* **hunts:** keep every user filter when a view becomes a rule ([#625](https://github.com/hyperi-io/dfe-engine/issues/625)) ([716274c](https://github.com/hyperi-io/dfe-engine/commit/716274c503162bae364ba00ba0779b0f39d5cd2c))
* **hunts:** quote rule literals, revive hunt tests ([#630](https://github.com/hyperi-io/dfe-engine/issues/630)) ([d777df0](https://github.com/hyperi-io/dfe-engine/commit/d777df012da455ff1048101752dad80ce0168977)), closes [#626](https://github.com/hyperi-io/dfe-engine/issues/626)
* **hunts:** read rule SQL with one parser, literals and all ([#629](https://github.com/hyperi-io/dfe-engine/issues/629)) ([2a78b33](https://github.com/hyperi-io/dfe-engine/commit/2a78b33b2be1035e072500cfdde223e6e44e68ff))
* **hunts:** refuse a hunt claim another runner holds ([#636](https://github.com/hyperi-io/dfe-engine/issues/636)) ([627c479](https://github.com/hyperi-io/dfe-engine/commit/627c479a0da3a8cb8d8375a1f73f2c99e4c08d2c))
* **hunts:** stop a runner re-running a finished fire ([#633](https://github.com/hyperi-io/dfe-engine/issues/633)) ([066728c](https://github.com/hyperi-io/dfe-engine/commit/066728c2f0d2508ad77031dff061de4d6fa48dcf))
* **hyperdx:** name the offsets tile for what it shows ([#616](https://github.com/hyperi-io/dfe-engine/issues/616)) ([1a6afb7](https://github.com/hyperi-io/dfe-engine/commit/1a6afb786dfdf6c167864cb4f98bf4f68caf5d19))
* **hyperdx:** offset panel skips the revoke zero ([#615](https://github.com/hyperi-io/dfe-engine/issues/615)) ([ecbbc9a](https://github.com/hyperi-io/dfe-engine/commit/ecbbc9a07f9bad684c081e6a53606b22ef3007ee)), closes [#234](https://github.com/hyperi-io/dfe-engine/issues/234)
* **hyperdx:** split the Kafka client tiles by client type ([#617](https://github.com/hyperi-io/dfe-engine/issues/617)) ([45e832b](https://github.com/hyperi-io/dfe-engine/commit/45e832b8a6704d6eec45adfa1b3496eb569d3fab))
* install helm as a native tool so the overlay render test runs in CI ([#658](https://github.com/hyperi-io/dfe-engine/issues/658)) ([736e7d6](https://github.com/hyperi-io/dfe-engine/commit/736e7d6f987e71129fd9c4a044ba37d57efac451))
* k8s profiles emit empty lists, no namespaces ([#632](https://github.com/hyperi-io/dfe-engine/issues/632)) ([76d50bf](https://github.com/hyperi-io/dfe-engine/commit/76d50bf795b07fad2f1138e7a26439d240d4d23e))
* link idp groups by id, send pkce, tighten cors and key ttl ([#669](https://github.com/hyperi-io/dfe-engine/issues/669)) ([189adc8](https://github.com/hyperi-io/dfe-engine/commit/189adc85f2227b8b0f36696f64ab5544ff8f04c0))
* list overrides replace, never extend ([#634](https://github.com/hyperi-io/dfe-engine/issues/634)) ([6b42ea9](https://github.com/hyperi-io/dfe-engine/commit/6b42ea9b01122a0825d17b3a173ccee23f16906f))
* make the raw query route admin-only and read-only ([#666](https://github.com/hyperi-io/dfe-engine/issues/666)) ([5b11f74](https://github.com/hyperi-io/dfe-engine/commit/5b11f7483b04ce8edeacdd979da4223132828ecc))
* merge surface refreshes, drop namespace names ([#631](https://github.com/hyperi-io/dfe-engine/issues/631)) ([cef1197](https://github.com/hyperi-io/dfe-engine/commit/cef1197c4aeaae37c9ba973ee59181d3fbe6beb9))
* **models:** start a new vrl source's group at the log start ([#586](https://github.com/hyperi-io/dfe-engine/issues/586)) ([b99c0d2](https://github.com/hyperi-io/dfe-engine/commit/b99c0d240f2437ef43927ff73a6eb330f9d57087))
* **query:** a configured adapter reaches its own server ([#650](https://github.com/hyperi-io/dfe-engine/issues/650)) ([3a4cffc](https://github.com/hyperi-io/dfe-engine/commit/3a4cffcba32703a85d55bd438f8ee7a5d7b38d8d))
* **query:** four ClickHouse adapter defects ([#646](https://github.com/hyperi-io/dfe-engine/issues/646)) ([c8b0b28](https://github.com/hyperi-io/dfe-engine/commit/c8b0b281849dfd08e9d08468f1ecd78d960c35a5))
* refuse archiving a fetched source on direct ([#662](https://github.com/hyperi-io/dfe-engine/issues/662)) ([e421abe](https://github.com/hyperi-io/dfe-engine/commit/e421abe9cd344456b3f66e25e54c03b385b6aee3))
* refuse direct routes into archived sources ([#663](https://github.com/hyperi-io/dfe-engine/issues/663)) ([c33f73c](https://github.com/hyperi-io/dfe-engine/commit/c33f73c820c54c234ab816257ba62da9e55681e5))
* report the HyperDX identity and role on /me ([#643](https://github.com/hyperi-io/dfe-engine/issues/643)) ([f06da87](https://github.com/hyperi-io/dfe-engine/commit/f06da87bb7014bbc7e1fb12f1cc571fa3fbc3939))
* **retention:** an admin can set the default TTL ([#652](https://github.com/hyperi-io/dfe-engine/issues/652)) ([604240b](https://github.com/hyperi-io/dfe-engine/commit/604240b4ec76c580a4d02600123d7a6ccfda9e68))
* **rules:** ask ClickHouse to parse a rule, not sqlglot ([#647](https://github.com/hyperi-io/dfe-engine/issues/647)) ([29d567a](https://github.com/hyperi-io/dfe-engine/commit/29d567a15a77940d2f347daef8ac4ee8c78a8aec)), closes [#641](https://github.com/hyperi-io/dfe-engine/issues/641)
* **rules:** refuse a rule the hunt runner cannot compile ([#628](https://github.com/hyperi-io/dfe-engine/issues/628)) ([4d05db2](https://github.com/hyperi-io/dfe-engine/commit/4d05db2eb0151d77693b16049a311c70da08c673))
* **rules:** refuse match-all rules, warn on volume ([#638](https://github.com/hyperi-io/dfe-engine/issues/638)) ([809645e](https://github.com/hyperi-io/dfe-engine/commit/809645e911c8053e6f043cb08344013b7c84b368))
* **rules:** refuse what a rule cannot store, strip the time placeholder ([#653](https://github.com/hyperi-io/dfe-engine/issues/653)) ([44caf6c](https://github.com/hyperi-io/dfe-engine/commit/44caf6caee59d78a43ee7ba3fb8b9406fbf0810e)), closes [#416](https://github.com/hyperi-io/dfe-engine/issues/416) [#415](https://github.com/hyperi-io/dfe-engine/issues/415)
* say when the receiver dials loader.grpc_endpoint ([#609](https://github.com/hyperi-io/dfe-engine/issues/609)) ([d37103b](https://github.com/hyperi-io/dfe-engine/commit/d37103b7800dc798b47d2a5d676ed94b05324acd))
* **schema:** a refused table change still adds new columns ([#654](https://github.com/hyperi-io/dfe-engine/issues/654)) ([0838e8b](https://github.com/hyperi-io/dfe-engine/commit/0838e8bdef9336286e243a9e3ba8297b7bae0a98))
* **scim:** a failed provision leaves no account ([#613](https://github.com/hyperi-io/dfe-engine/issues/613)) ([2fbf763](https://github.com/hyperi-io/dfe-engine/commit/2fbf763c8a60d6d07f8c893c2015e006f19bc58d))
* **services:** keep the sections a config PUT leaves out ([#649](https://github.com/hyperi-io/dfe-engine/issues/649)) ([106cd7e](https://github.com/hyperi-io/dfe-engine/commit/106cd7e3c4e0995149c9a00fb0b7d945d0f50e6a)), closes [#562](https://github.com/hyperi-io/dfe-engine/issues/562)
* **surfaces:** name each app's real metrics and no deployment's address ([#627](https://github.com/hyperi-io/dfe-engine/issues/627)) ([38a22bc](https://github.com/hyperi-io/dfe-engine/commit/38a22bcd158d09e4a0b271bb0c5f5c6841e637b3))
* take the pyjwt and oauthlib cve fixes ([#664](https://github.com/hyperi-io/dfe-engine/issues/664)) ([8d43fd5](https://github.com/hyperi-io/dfe-engine/commit/8d43fd510de19a23e9f0895ec3262996e7d3707f))
* tell a compose operator to restart the fetcher when its source changes ([#661](https://github.com/hyperi-io/dfe-engine/issues/661)) ([db42339](https://github.com/hyperi-io/dfe-engine/commit/db42339fab3546ae8aec730a90ba8a9c611abec1))
* **tests:** hold the loader contract to v1.18.45, the release rc.14 ships ([#599](https://github.com/hyperi-io/dfe-engine/issues/599)) ([b553b6d](https://github.com/hyperi-io/dfe-engine/commit/b553b6d60835a6b996d20c8b652d9a244843212a))
* **tests:** run the suites the nightly skipped ([#644](https://github.com/hyperi-io/dfe-engine/issues/644)) ([f9dbd13](https://github.com/hyperi-io/dfe-engine/commit/f9dbd13324463648fd6ed2f98c5d1919643e37e6))
* **yaml:** a failed write no longer breaks every later one, and every write is verified ([#596](https://github.com/hyperi-io/dfe-engine/issues/596)) ([df62d56](https://github.com/hyperi-io/dfe-engine/commit/df62d56fa8a806b555a586eeaaf884d8490b84c1))

## [1.22.10](https://github.com/hyperi-io/dfe-engine/compare/v1.22.9...v1.22.10) (2026-09-27)

### Bug Fixes

* **api:** mask an alert destination's URL, and answer a guess the same way twice ([#578](https://github.com/hyperi-io/dfe-engine/issues/578)) ([f935f04](https://github.com/hyperi-io/dfe-engine/commit/f935f04c104475e08259b8958d84233476cd603d)), closes [#562](https://github.com/hyperi-io/dfe-engine/issues/562)
* **auth:** bind a proxied subject by the name it can actually reach ([#575](https://github.com/hyperi-io/dfe-engine/issues/575)) ([3bdf728](https://github.com/hyperi-io/dfe-engine/commit/3bdf728766519ddb4cbfecbb65de3bbd66987768)), closes [#564](https://github.com/hyperi-io/dfe-engine/issues/564)
* **auth:** move platform_grants into auth, drop the unread connection map ([#573](https://github.com/hyperi-io/dfe-engine/issues/573)) ([0f19854](https://github.com/hyperi-io/dfe-engine/commit/0f19854c0d9e8ccacc8c8d2e3460ef883a98d8e9)), closes [#565](https://github.com/hyperi-io/dfe-engine/issues/565)
* **gitops:** bound the merge-poll fetch and the startup clone ([#572](https://github.com/hyperi-io/dfe-engine/issues/572)) ([704e20b](https://github.com/hyperi-io/dfe-engine/commit/704e20b2374498c046190e06b15b12fbd117a177)), closes [#566](https://github.com/hyperi-io/dfe-engine/issues/566)
* **tests:** drop the hunts stats hook, keep the .env lookup inside the checkout ([#570](https://github.com/hyperi-io/dfe-engine/issues/570)) ([d63360d](https://github.com/hyperi-io/dfe-engine/commit/d63360de22c3a50864f422d85efe00c0db566a8e)), closes [#569](https://github.com/hyperi-io/dfe-engine/issues/569)

## [1.22.9](https://github.com/hyperi-io/dfe-engine/compare/v1.22.8...v1.22.9) (2026-09-27)

### Bug Fixes

* default images to ghcr, scrub estate values ([#559](https://github.com/hyperi-io/dfe-engine/issues/559)) ([5da5ab3](https://github.com/hyperi-io/dfe-engine/commit/5da5ab38247d57294fafb9537908b7140b5e455d))
* **gitops:** bound and retry deploy-repo writes ([#560](https://github.com/hyperi-io/dfe-engine/issues/560)) ([76fa08d](https://github.com/hyperi-io/dfe-engine/commit/76fa08d0779b47488b2cd17485939b659698be53))
* **routing:** keep the _load key on direct sinks ([#561](https://github.com/hyperi-io/dfe-engine/issues/561)) ([9aa48ca](https://github.com/hyperi-io/dfe-engine/commit/9aa48ca5029880647cdb56fb49684223c56d17f0))

## [1.22.8](https://github.com/hyperi-io/dfe-engine/compare/v1.22.7...v1.22.8) (2026-09-27)

### Bug Fixes

* let the archiver pick its own roll interval ([#556](https://github.com/hyperi-io/dfe-engine/issues/556)) ([2ff12e6](https://github.com/hyperi-io/dfe-engine/commit/2ff12e6735be6886deb8f57510c7b824bff5e5b5)), closes [#98](https://github.com/hyperi-io/dfe-engine/issues/98) [#539](https://github.com/hyperi-io/dfe-engine/issues/539)
* rebuild on scalo 2.30.5 ([228a9f3](https://github.com/hyperi-io/dfe-engine/commit/228a9f31374bf97db1870a3b2d4a8716dbc857d9))
* take held-ack keys, stop echoing credentials ([#537](https://github.com/hyperi-io/dfe-engine/issues/537)) ([7c668f7](https://github.com/hyperi-io/dfe-engine/commit/7c668f705d2b55bf0813d820625c827229be726b))

## [1.22.7](https://github.com/hyperi-io/dfe-engine/compare/v1.22.6...v1.22.7) (2026-09-26)

### Bug Fixes

* **api:** say setup-status never carries the pending merge ([#551](https://github.com/hyperi-io/dfe-engine/issues/551)) ([92f3edf](https://github.com/hyperi-io/dfe-engine/commit/92f3edffdb8ca4a4122df99ba1f7b7efc145beb5))
* **auth:** report default credentials from the live admin state ([#555](https://github.com/hyperi-io/dfe-engine/issues/555)) ([a165d43](https://github.com/hyperi-io/dfe-engine/commit/a165d43febfdbb985f7a6305810fc7e21056186c))
* **tests:** drop the test stats nothing reads ([#552](https://github.com/hyperi-io/dfe-engine/issues/552)) ([840f861](https://github.com/hyperi-io/dfe-engine/commit/840f8614973c6c04af256c5b6bb5faf5c2250b99))
* **tests:** refuse a temp root inside a checkout ([#550](https://github.com/hyperi-io/dfe-engine/issues/550)) ([5f4f57c](https://github.com/hyperi-io/dfe-engine/commit/5f4f57cd2b0ce055451f2b87f7183550981a1d67)), closes [#548](https://github.com/hyperi-io/dfe-engine/issues/548)
* **tests:** run the cross-repo contract tests in CI ([#554](https://github.com/hyperi-io/dfe-engine/issues/554)) ([c70f992](https://github.com/hyperi-io/dfe-engine/commit/c70f992e349235f928d03f7124f7912049af794e)), closes [#553](https://github.com/hyperi-io/dfe-engine/issues/553)

## [1.22.6](https://github.com/hyperi-io/dfe-engine/compare/v1.22.5...v1.22.6) (2026-09-26)

### Bug Fixes

* **auth:** a password floor on every route that sets one, and no echo in SCIM errors ([#547](https://github.com/hyperi-io/dfe-engine/issues/547)) ([aea175c](https://github.com/hyperi-io/dfe-engine/commit/aea175c32f5fc7350be5645ce7d3a859b32e8cf3))

## [1.22.5](https://github.com/hyperi-io/dfe-engine/compare/v1.22.4...v1.22.5) (2026-09-26)

### Bug Fixes

* **auth:** force a password change at first login ([#546](https://github.com/hyperi-io/dfe-engine/issues/546)) ([6e94858](https://github.com/hyperi-io/dfe-engine/commit/6e948587e2d5ba05719616b0907a7a3995daabb6))

## [1.22.4](https://github.com/hyperi-io/dfe-engine/compare/v1.22.3...v1.22.4) (2026-09-26)

### Bug Fixes

* write custom env files 0640 in their directory's group ([#545](https://github.com/hyperi-io/dfe-engine/issues/545)) ([9ce1146](https://github.com/hyperi-io/dfe-engine/commit/9ce1146ae9ffcffcd755368a1e13dd785917db2d))

## [1.22.3](https://github.com/hyperi-io/dfe-engine/compare/v1.22.2...v1.22.3) (2026-09-26)

### Bug Fixes

* k8s e2e -- reset keeps the deployer's pools, one commit per seed, handlers off the event loop ([#544](https://github.com/hyperi-io/dfe-engine/issues/544)) ([e91dbb1](https://github.com/hyperi-io/dfe-engine/commit/e91dbb11f0a91b2cc5883b64a417dbe7037bd968))

## [1.22.2](https://github.com/hyperi-io/dfe-engine/compare/v1.22.1...v1.22.2) (2026-09-26)

### Bug Fixes

* **kafka:** create and converge every topic with compression.type=producer ([#542](https://github.com/hyperi-io/dfe-engine/issues/542)) ([1a31443](https://github.com/hyperi-io/dfe-engine/commit/1a3144387a31662d35e45eaae5ed2b6c73246c86))
* **openapi:** stamp the committed spec from VERSION and regenerate at 1.22.1 ([#543](https://github.com/hyperi-io/dfe-engine/issues/543)) ([f1605bc](https://github.com/hyperi-io/dfe-engine/commit/f1605bcd6ce55cfa4792b83e6c82257153f4ebd9)), closes [#542](https://github.com/hyperi-io/dfe-engine/issues/542) [#542](https://github.com/hyperi-io/dfe-engine/issues/542)

## [1.22.1](https://github.com/hyperi-io/dfe-engine/compare/v1.22.0...v1.22.1) (2026-09-26)

### Bug Fixes

* **ci:** give the pip-audit warn its reason, and point two docs at dfe-schemas ([#535](https://github.com/hyperi-io/dfe-engine/issues/535)) ([2e89686](https://github.com/hyperi-io/dfe-engine/commit/2e8968664e3e17b87ee9eea21200d49342d2d954))
* **ci:** keep the wheel off PyPI under the key that survives ([#536](https://github.com/hyperi-io/dfe-engine/issues/536)) ([965e664](https://github.com/hyperi-io/dfe-engine/commit/965e664fe2eed30e605afb8d3987f57e32284570))
* correct stale scaling and Valkey docs ([#533](https://github.com/hyperi-io/dfe-engine/issues/533)) ([1b49e5e](https://github.com/hyperi-io/dfe-engine/commit/1b49e5e91303c9cf17cca359dfa4868a58c55302))
* **deploy:** a generated deployment no longer scales on raw consumer lag ([#532](https://github.com/hyperi-io/dfe-engine/issues/532)) ([5e8e477](https://github.com/hyperi-io/dfe-engine/commit/5e8e477ef4021b9c242e13af186615394b6899a7))
* OIDC user tracking ([#534](https://github.com/hyperi-io/dfe-engine/issues/534)) ([e4ad076](https://github.com/hyperi-io/dfe-engine/commit/e4ad076cfee5e9fc6209aa241271f47f811e7e53))
* scope reset_all to the instances it actually seeds ([#541](https://github.com/hyperi-io/dfe-engine/issues/541)) ([2c9435d](https://github.com/hyperi-io/dfe-engine/commit/2c9435dd5985cf52248cb6fca1533c5af75cba96))

## [1.22.0](https://github.com/hyperi-io/dfe-engine/compare/v1.21.2...v1.22.0) (2026-09-24)

### Features

* **exchange:** import and export every schema and source ([51a061d](https://github.com/hyperi-io/dfe-engine/commit/51a061deb22e3f6c6b10637d255236c4c13a513f))

### Bug Fixes

* **api:** name the schema version the deploy could not find ([#520](https://github.com/hyperi-io/dfe-engine/issues/520)) ([476162d](https://github.com/hyperi-io/dfe-engine/commit/476162d7d9025a3930f6fdfd7e8cbb4d1b81c262))
* **appmgmt:** Compose runs one fetcher per source, several of one type included ([ab09c3a](https://github.com/hyperi-io/dfe-engine/commit/ab09c3a06492989d2d1e0dfa54648ff1e36a4095))
* **appmgmt:** let the receiver resolve its own loader destination ([#441](https://github.com/hyperi-io/dfe-engine/issues/441)) ([e2d891a](https://github.com/hyperi-io/dfe-engine/commit/e2d891a57c9e1f4097002e8f9d941b442d804833)), closes [#436](https://github.com/hyperi-io/dfe-engine/issues/436) [#401](https://github.com/hyperi-io/dfe-engine/issues/401)
* **auth:** publish the admin hash the boot reconcile writes ([#458](https://github.com/hyperi-io/dfe-engine/issues/458)) ([212577a](https://github.com/hyperi-io/dfe-engine/commit/212577ac4389caa1157275277a4fd1fff8c53c9b)), closes [#457](https://github.com/hyperi-io/dfe-engine/issues/457)
* **auth:** take the display name from the IdP ([#428](https://github.com/hyperi-io/dfe-engine/issues/428)) ([dd8abd4](https://github.com/hyperi-io/dfe-engine/commit/dd8abd4f4c9b27bc64e1568e275d06b5185a6a0f)), closes [#307](https://github.com/hyperi-io/dfe-engine/issues/307)
* **ci:** fail a PR whose base is not main ([#467](https://github.com/hyperi-io/dfe-engine/issues/467)) ([d6744c6](https://github.com/hyperi-io/dfe-engine/commit/d6744c6730191cc8a3cf89ea13585514658135da)), closes [#455](https://github.com/hyperi-io/dfe-engine/issues/455)
* **ci:** record why the two security gates are turned down ([#511](https://github.com/hyperi-io/dfe-engine/issues/511)) ([f8c1180](https://github.com/hyperi-io/dfe-engine/commit/f8c1180074a7351c205a2305da93558fec7392c4)), closes [hyperi-ci#250](https://github.com/hyperi-io/hyperi-ci/issues/250) [#250](https://github.com/hyperi-io/dfe-engine/issues/250)
* **deploy:** report a _load topic the version no longer feeds ([#517](https://github.com/hyperi-io/dfe-engine/issues/517)) ([7dedf42](https://github.com/hyperi-io/dfe-engine/commit/7dedf429085a9c6f85942f22c9aae65a7baef74c)), closes [dfe-engine#515](https://github.com/hyperi-io/dfe-engine/issues/515)
* **deps:** update dependency node to v24.21.0 ([575844d](https://github.com/hyperi-io/dfe-engine/commit/575844d34de146cd153447f9678389920c01154b))
* **docs:** lead the README with the data evolution thesis ([#465](https://github.com/hyperi-io/dfe-engine/issues/465)) ([87bcb94](https://github.com/hyperi-io/dfe-engine/commit/87bcb94fd79ab146591f92862d531e54bbe0b694))
* **docs:** put the working guide in the README's ## Context section ([#446](https://github.com/hyperi-io/dfe-engine/issues/446)) ([49ca139](https://github.com/hyperi-io/dfe-engine/commit/49ca139e11e2ec46d0480dbf6aaa634625f8cd73))
* **e2e:** cover acceptance 1.2, 2.8 and stage 3 -- no step is uncovered now ([#518](https://github.com/hyperi-io/dfe-engine/issues/518)) ([6253892](https://github.com/hyperi-io/dfe-engine/commit/625389282624949321c9c7c48ab4400baf3d8e07))
* **e2e:** cover acceptance steps 2.4 and 2.5 ([#516](https://github.com/hyperi-io/dfe-engine/issues/516)) ([db3fa94](https://github.com/hyperi-io/dfe-engine/commit/db3fa94b5c2cbf2f63b98649a28bdd8267102809)), closes [hyperi-ci#250](https://github.com/hyperi-io/hyperi-ci/issues/250) [#250](https://github.com/hyperi-io/dfe-engine/issues/250)
* **e2e:** seed one source per transform app ([618c837](https://github.com/hyperi-io/dfe-engine/commit/618c837c6063f90381387ae0702542de1928a66a))
* land main-topic sources on the shared topic ([#427](https://github.com/hyperi-io/dfe-engine/issues/427)) ([4ea3de5](https://github.com/hyperi-io/dfe-engine/commit/4ea3de502b27b2986b33ad5cd02b5c69c4559086)), closes [#432](https://github.com/hyperi-io/dfe-engine/issues/432)
* name scalo, not rustlib or pylib ([#507](https://github.com/hyperi-io/dfe-engine/issues/507)) ([8ff6e02](https://github.com/hyperi-io/dfe-engine/commit/8ff6e028b63048d8b7760a3502b7fa30c465b397))
* name the release key, and correct which apps ship no secret marker ([#447](https://github.com/hyperi-io/dfe-engine/issues/447)) ([76e6a07](https://github.com/hyperi-io/dfe-engine/commit/76e6a07b073cb13c3cb432a82f12558964b7d0a0)), closes [#61](https://github.com/hyperi-io/dfe-engine/issues/61)
* **pipeline:** end both packaged yaml files with a newline ([5bf075c](https://github.com/hyperi-io/dfe-engine/commit/5bf075c94f27b4661d87e9aafea0db04ceb04fea))
* raise the Python floor to 3.14 ([c9fdd5d](https://github.com/hyperi-io/dfe-engine/commit/c9fdd5dc8218489934ab2c6302dcce307d001449))
* rebuild on scalo 2.30.3 for the credential masking fix ([e11a135](https://github.com/hyperi-io/dfe-engine/commit/e11a135df1b3090f4b18c582910c3d297dbfa671))
* **schema:** a source with no header gets the profile its DDL config declares ([#438](https://github.com/hyperi-io/dfe-engine/issues/438)) ([79cfc82](https://github.com/hyperi-io/dfe-engine/commit/79cfc828ceadaa2964c13a041c73161716c30206))
* **schema:** generate indexes from the question, not the ClickHouse index name ([66fff6a](https://github.com/hyperi-io/dfe-engine/commit/66fff6a47b9f7f681c8885f66b2b6a27b153e982))
* **schema:** give a derived schema a store, an API and a way to reach the loader ([#454](https://github.com/hyperi-io/dfe-engine/issues/454)) ([08ce433](https://github.com/hyperi-io/dfe-engine/commit/08ce4334d4f7609ec0bc6e26900e45d3488a3f04))
* **schema:** make a derived schema select from its base instead of appending to it ([#450](https://github.com/hyperi-io/dfe-engine/issues/450)) ([ad944d7](https://github.com/hyperi-io/dfe-engine/commit/ad944d71c10c7f4ad200b71fe7e74adcbfb7d1a7))
* **schema:** measure a column's cardinality instead of guessing it ([#461](https://github.com/hyperi-io/dfe-engine/issues/461)) ([1cc89fb](https://github.com/hyperi-io/dfe-engine/commit/1cc89fbba2d070a66714f6d776ed74d327c1219f)), closes [#454](https://github.com/hyperi-io/dfe-engine/issues/454)
* **schema:** name the version json-paths used, and record the pin asymmetry ([#514](https://github.com/hyperi-io/dfe-engine/issues/514)) ([71527fa](https://github.com/hyperi-io/dfe-engine/commit/71527fadb4cae13af5b957c28d796b0a016d9136)), closes [#512](https://github.com/hyperi-io/dfe-engine/issues/512) [#501](https://github.com/hyperi-io/dfe-engine/issues/501) [#504](https://github.com/hyperi-io/dfe-engine/issues/504)
* **schema:** promote with [@source](https://github.com/source), not [@copy](https://github.com/copy) ([#463](https://github.com/hyperi-io/dfe-engine/issues/463)) ([502c25a](https://github.com/hyperi-io/dfe-engine/commit/502c25a7a7f73103ea314e5f6c349a01fad2d3c4))
* **schema:** read the retired index vocabulary ([31191d4](https://github.com/hyperi-io/dfe-engine/commit/31191d491fd4a0ccddf794d4852923d187e1630b))
* **schemas:** read meta_schema off the version's schema config ([c53c7e6](https://github.com/hyperi-io/dfe-engine/commit/c53c7e672cfc84e41272d3c1418f621789ea5581))
* **schema:** stop the Elastic importer guessing cardinality from a field type ([#451](https://github.com/hyperi-io/dfe-engine/issues/451)) ([d8996ca](https://github.com/hyperi-io/dfe-engine/commit/d8996ca422252308a416ff996adfddb3936b6a9e))
* **security:** bind SCIM to its OIDC provider ([#506](https://github.com/hyperi-io/dfe-engine/issues/506)) ([73cbd8e](https://github.com/hyperi-io/dfe-engine/commit/73cbd8eb882e206f0d301467fd19f37c29d962c9)), closes [#502](https://github.com/hyperi-io/dfe-engine/issues/502)
* **security:** floor protected names at the store ([#508](https://github.com/hyperi-io/dfe-engine/issues/508)) ([6aa068e](https://github.com/hyperi-io/dfe-engine/commit/6aa068e065976fc095c32f89231bc4157ae3a920)), closes [#502](https://github.com/hyperi-io/dfe-engine/issues/502)
* **security:** refuse a cross-identity JIT write, and floor the recovery credentials ([#502](https://github.com/hyperi-io/dfe-engine/issues/502)) ([4270374](https://github.com/hyperi-io/dfe-engine/commit/427037482709de711e874c17da6e00b59730ebcf))
* seven defects from the rc.14 issue sweep ([#529](https://github.com/hyperi-io/dfe-engine/issues/529)) ([43132f3](https://github.com/hyperi-io/dfe-engine/commit/43132f3429f52a129d1f210fdfd1c5132d2b78ba)), closes [#439](https://github.com/hyperi-io/dfe-engine/issues/439) [#440](https://github.com/hyperi-io/dfe-engine/issues/440) [#452](https://github.com/hyperi-io/dfe-engine/issues/452) [#488](https://github.com/hyperi-io/dfe-engine/issues/488) [#489](https://github.com/hyperi-io/dfe-engine/issues/489) [#491](https://github.com/hyperi-io/dfe-engine/issues/491) [#526](https://github.com/hyperi-io/dfe-engine/issues/526) [#429](https://github.com/hyperi-io/dfe-engine/issues/429) [#439](https://github.com/hyperi-io/dfe-engine/issues/439) [#440](https://github.com/hyperi-io/dfe-engine/issues/440) [#452](https://github.com/hyperi-io/dfe-engine/issues/452) [#488](https://github.com/hyperi-io/dfe-engine/issues/488) [#490](https://github.com/hyperi-io/dfe-engine/issues/490) [#491](https://github.com/hyperi-io/dfe-engine/issues/491) [#489](https://github.com/hyperi-io/dfe-engine/issues/489) [#526](https://github.com/hyperi-io/dfe-engine/issues/526) [#429](https://github.com/hyperi-io/dfe-engine/issues/429)
* seven rc.14 engine defects and scalo 2.30.2 ([#530](https://github.com/hyperi-io/dfe-engine/issues/530)) ([12afb0e](https://github.com/hyperi-io/dfe-engine/commit/12afb0e8ee518f1ddfd6a45f5014e1baa7d67ee6)), closes [#443](https://github.com/hyperi-io/dfe-engine/issues/443) [#523](https://github.com/hyperi-io/dfe-engine/issues/523) [#524](https://github.com/hyperi-io/dfe-engine/issues/524) [#525](https://github.com/hyperi-io/dfe-engine/issues/525) [#526](https://github.com/hyperi-io/dfe-engine/issues/526) [#527](https://github.com/hyperi-io/dfe-engine/issues/527) [#513](https://github.com/hyperi-io/dfe-engine/issues/513)
* **sigma:** read the current index vocabulary, and emit a form the text index can prune ([#509](https://github.com/hyperi-io/dfe-engine/issues/509)) ([baaf431](https://github.com/hyperi-io/dfe-engine/commit/baaf4311ff7db5f3bc6a2848b067ddb41778a943)), closes [#497](https://github.com/hyperi-io/dfe-engine/issues/497) [#496](https://github.com/hyperi-io/dfe-engine/issues/496)
* **sources:** deploy the current version, not the one already deployed ([#478](https://github.com/hyperi-io/dfe-engine/issues/478)) ([bbc713a](https://github.com/hyperi-io/dfe-engine/commit/bbc713a4255070f1867e6472258725db4c90fa79)), closes [#476](https://github.com/hyperi-io/dfe-engine/issues/476) [#474](https://github.com/hyperi-io/dfe-engine/issues/474)
* **sources:** let a null transform release the app, like transport and archive ([#485](https://github.com/hyperi-io/dfe-engine/issues/485)) ([9af39d5](https://github.com/hyperi-io/dfe-engine/commit/9af39d54923ec3ce601b40848185b76e8046a1e0)), closes [#484](https://github.com/hyperi-io/dfe-engine/issues/484)
* **tests:** check the CLI sees what the API sees ([#482](https://github.com/hyperi-io/dfe-engine/issues/482)) ([789d3e5](https://github.com/hyperi-io/dfe-engine/commit/789d3e5689a6292b0bb9464ee553b59950145275))
* **tests:** let the worker count come from the host, not this file ([ba35d2f](https://github.com/hyperi-io/dfe-engine/commit/ba35d2faf4e1f36e5ab405371978f785821a4bf0))
* **tests:** walk the data-evolution path as a live suite ([#460](https://github.com/hyperi-io/dfe-engine/issues/460)) ([b1bfe0d](https://github.com/hyperi-io/dfe-engine/commit/b1bfe0d039b6e3d4a826861ea6bd9282d7d9140a)), closes [dfe-engine#459](https://github.com/hyperi-io/dfe-engine/issues/459) [dfe-loader#184](https://github.com/hyperi-io/dfe-loader/issues/184)
* **topics:** key the strand check on the landing topic's base ([#521](https://github.com/hyperi-io/dfe-engine/issues/521)) ([b9410a7](https://github.com/hyperi-io/dfe-engine/commit/b9410a7cebb44a84053aa2d91ce25a328888588c)), closes [#515](https://github.com/hyperi-io/dfe-engine/issues/515) [#520](https://github.com/hyperi-io/dfe-engine/issues/520) [#513](https://github.com/hyperi-io/dfe-engine/issues/513)
* tweaks ([#444](https://github.com/hyperi-io/dfe-engine/issues/444)) ([fbc9128](https://github.com/hyperi-io/dfe-engine/commit/fbc9128599cf98142e835216449cc839a619cf22))

## [1.21.2](https://github.com/hyperi-io/dfe-engine/compare/v1.21.1...v1.21.2) (2026-09-17)

### Bug Fixes

* **schema:** a partial schemas volume no longer shadows the seed ([#435](https://github.com/hyperi-io/dfe-engine/issues/435)) ([90de9a3](https://github.com/hyperi-io/dfe-engine/commit/90de9a3dc3b96bb15e3700840d4d36ac485429d2)), closes [#434](https://github.com/hyperi-io/dfe-engine/issues/434)

## [1.21.1](https://github.com/hyperi-io/dfe-engine/compare/v1.21.0...v1.21.1) (2026-09-17)

### Bug Fixes

* **schema:** take dfe-schemas 0.2.7, thread tiering, and clamp replication to the real broker count ([a8be0a3](https://github.com/hyperi-io/dfe-engine/commit/a8be0a39e021c6f9cb03dd4c5b6707c04d40021e))

## [1.21.0](https://github.com/hyperi-io/dfe-engine/compare/v1.20.20...v1.21.0) (2026-09-17)

### Features

* **schema:** dfe-engine bootstraps every schema object from the dfe-schemas manifest ([eda7a52](https://github.com/hyperi-io/dfe-engine/commit/eda7a5273ef31f2cef2abf6a31463f8c699ac61c))

## [1.20.20](https://github.com/hyperi-io/dfe-engine/compare/v1.20.19...v1.20.20) (2026-09-16)

### Bug Fixes

* ten small correctness fixes across the engine's written and served config ([be79770](https://github.com/hyperi-io/dfe-engine/commit/be797705ed99f37cf9719f30d664168b1278af2f)), closes [#253](https://github.com/hyperi-io/dfe-engine/issues/253) [#374](https://github.com/hyperi-io/dfe-engine/issues/374) [#335](https://github.com/hyperi-io/dfe-engine/issues/335) [#194](https://github.com/hyperi-io/dfe-engine/issues/194) [#307](https://github.com/hyperi-io/dfe-engine/issues/307) [#159](https://github.com/hyperi-io/dfe-engine/issues/159) [#155](https://github.com/hyperi-io/dfe-engine/issues/155) [#405](https://github.com/hyperi-io/dfe-engine/issues/405)

## [1.20.19](https://github.com/hyperi-io/dfe-engine/compare/v1.20.18...v1.20.19) (2026-09-16)

### Bug Fixes

* one connector type per source, on the write and on the compose ([9b5e0ee](https://github.com/hyperi-io/dfe-engine/commit/9b5e0ee4ee1ecf81ae5e2f328ed5eef12f1c268d)), closes [#412](https://github.com/hyperi-io/dfe-engine/issues/412)

## [1.20.18](https://github.com/hyperi-io/dfe-engine/compare/v1.20.17...v1.20.18) (2026-09-16)

### Bug Fixes

* re-vendor apps.yaml from the dfe-infra ssot ([b3245e5](https://github.com/hyperi-io/dfe-engine/commit/b3245e54885db089e0d2895d5f82e9d0efc3923f))

## [1.20.17](https://github.com/hyperi-io/dfe-engine/compare/v1.20.16...v1.20.17) (2026-09-16)

### Bug Fixes

* stop writing a hyperdx connection so the fork can seed the per-org one ([471f85d](https://github.com/hyperi-io/dfe-engine/commit/471f85d2b011a432c1829aedd430887ab124d149)), closes [#312](https://github.com/hyperi-io/dfe-engine/issues/312) [#206](https://github.com/hyperi-io/dfe-engine/issues/206) [#124](https://github.com/hyperi-io/dfe-engine/issues/124)

## [1.20.16](https://github.com/hyperi-io/dfe-engine/compare/v1.20.15...v1.20.16) (2026-09-15)

### Bug Fixes

* stop listing two coming transforms as KEDA scaling members ([8e25a41](https://github.com/hyperi-io/dfe-engine/commit/8e25a41d65e9bbd477459c5653b7dbacbac0e774)), closes [#338](https://github.com/hyperi-io/dfe-engine/issues/338)

## [1.20.15](https://github.com/hyperi-io/dfe-engine/compare/v1.20.14...v1.20.15) (2026-09-15)

### Bug Fixes

* name the in-cluster kafka listener, and finish the topic contract ([11b8075](https://github.com/hyperi-io/dfe-engine/commit/11b80756639caf286cb9872b42e284650d02c8f2)), closes [#98](https://github.com/hyperi-io/dfe-engine/issues/98) [#332](https://github.com/hyperi-io/dfe-engine/issues/332) [#97](https://github.com/hyperi-io/dfe-engine/issues/97)

## [1.20.14](https://github.com/hyperi-io/dfe-engine/compare/v1.20.13...v1.20.14) (2026-09-15)

### Bug Fixes

* read the pressure gauge under any prefix and make the hunt runner speak ([#403](https://github.com/hyperi-io/dfe-engine/issues/403)) ([5ae74c6](https://github.com/hyperi-io/dfe-engine/commit/5ae74c651fa0a0418f8a03718f92ba6ead2baeb7)), closes [dfe-infra#302](https://github.com/hyperi-io/dfe-infra/issues/302) [#379](https://github.com/hyperi-io/dfe-engine/issues/379) [#108](https://github.com/hyperi-io/dfe-engine/issues/108) [#357](https://github.com/hyperi-io/dfe-engine/issues/357)

## [1.20.13](https://github.com/hyperi-io/dfe-engine/compare/v1.20.12...v1.20.13) (2026-09-15)

### Bug Fixes

* give the archiver its inputs from the sources, and clear a deleted source's topics ([de7febb](https://github.com/hyperi-io/dfe-engine/commit/de7febb23a60ef89334ea88bd071def086f2b3cd)), closes [#365](https://github.com/hyperi-io/dfe-engine/issues/365) [#331](https://github.com/hyperi-io/dfe-engine/issues/331) [#362](https://github.com/hyperi-io/dfe-engine/issues/362)

## [1.20.12](https://github.com/hyperi-io/dfe-engine/compare/v1.20.11...v1.20.12) (2026-09-15)

### Bug Fixes

* compile the source DDL, keep the deployment's routing keys, create the first user ([#398](https://github.com/hyperi-io/dfe-engine/issues/398)) ([d204469](https://github.com/hyperi-io/dfe-engine/commit/d204469a184156ca9f8c59f5d2b260bed6b32b93)), closes [#360](https://github.com/hyperi-io/dfe-engine/issues/360) [#311](https://github.com/hyperi-io/dfe-engine/issues/311) [#369](https://github.com/hyperi-io/dfe-engine/issues/369) [#372](https://github.com/hyperi-io/dfe-engine/issues/372)
* **deps:** say what the dfe-schemas floor is pinned for ([#394](https://github.com/hyperi-io/dfe-engine/issues/394)) ([9d10e71](https://github.com/hyperi-io/dfe-engine/commit/9d10e715034ba2bf4518dc9d698a2a9f4cecf0f0))

## [1.20.11](https://github.com/hyperi-io/dfe-engine/compare/v1.20.10...v1.20.11) (2026-09-15)

### Bug Fixes

* **auth:** resolve oidc provider credentials through the secrets provider ([#397](https://github.com/hyperi-io/dfe-engine/issues/397)) ([d03e164](https://github.com/hyperi-io/dfe-engine/commit/d03e16457dd99af31f6611fe19f41516283b09e1)), closes [hyperi-io/dfe-ui#311](https://github.com/hyperi-io/dfe-ui/issues/311) [#392](https://github.com/hyperi-io/dfe-engine/issues/392)
* **schema:** the default TTL is the environment's ([#396](https://github.com/hyperi-io/dfe-engine/issues/396)) ([dad623a](https://github.com/hyperi-io/dfe-engine/commit/dad623afaaf9f41b1986e3a38c8404e8779a20bd))
* **schema:** TTL 0 keeps rows forever; registries come from dfe-schemas ([#393](https://github.com/hyperi-io/dfe-engine/issues/393)) ([ea3b59a](https://github.com/hyperi-io/dfe-engine/commit/ea3b59a3151ac689195635e3a896ce97a9aa86b6))

## [1.20.10](https://github.com/hyperi-io/dfe-engine/compare/v1.20.9...v1.20.10) (2026-09-15)

### Bug Fixes

* **sources:** report the restarts the app-overlay writes call for ([dd005c2](https://github.com/hyperi-io/dfe-engine/commit/dd005c296c529edbd448379f2c45b34aedb44827))

## [1.20.9](https://github.com/hyperi-io/dfe-engine/compare/v1.20.8...v1.20.9) (2026-09-15)

### Bug Fixes

* **apps:** re-vendor the catalogue so elastic and vrl follow dfe-infra ([#390](https://github.com/hyperi-io/dfe-engine/issues/390)) ([113bb2f](https://github.com/hyperi-io/dfe-engine/commit/113bb2fa5ba8ef3717e17e2177c7bcd6893c023b)), closes [#318](https://github.com/hyperi-io/dfe-engine/issues/318) [#320](https://github.com/hyperi-io/dfe-engine/issues/320) [#389](https://github.com/hyperi-io/dfe-engine/issues/389)

## [1.20.8](https://github.com/hyperi-io/dfe-engine/compare/v1.20.7...v1.20.8) (2026-09-15)

### Bug Fixes

* **auth:** role claim for HyperDX, no chart-set names in custom env, catalogue follows infra ([f6e31a5](https://github.com/hyperi-io/dfe-engine/commit/f6e31a5ff01ef6969982d152254101bab6ada2b0))

## [1.20.7](https://github.com/hyperi-io/dfe-engine/compare/v1.20.6...v1.20.7) (2026-09-14)

### Bug Fixes

* **api:** POST /sources documents the core-landing 409, and the archiver's chart-set paths are chart-derived ([fa957b2](https://github.com/hyperi-io/dfe-engine/commit/fa957b2272603013726f0a10e680422c03cda31a)), closes [#381](https://github.com/hyperi-io/dfe-engine/issues/381)
* **orgs:** seed orgs from config, validate names ([#385](https://github.com/hyperi-io/dfe-engine/issues/385)) ([489e76d](https://github.com/hyperi-io/dfe-engine/commit/489e76da9cc3f7777517f45a8042829019df5efd))

## [1.20.6](https://github.com/hyperi-io/dfe-engine/compare/v1.20.5...v1.20.6) (2026-09-14)

### Bug Fixes

* **api:** write an app's config through its contract, and custom env beside it ([4914477](https://github.com/hyperi-io/dfe-engine/commit/491447728607d2f568233ae1e570260c44d2820c))

## [1.20.5](https://github.com/hyperi-io/dfe-engine/compare/v1.20.4...v1.20.5) (2026-09-14)

### Bug Fixes

* **api:** serve each app's container contract and its per-instance config with provenance ([#382](https://github.com/hyperi-io/dfe-engine/issues/382)) ([43fecae](https://github.com/hyperi-io/dfe-engine/commit/43fecae71f8a20c5fe70ce55cef57b8dd3c14adb))

## [1.20.4](https://github.com/hyperi-io/dfe-engine/compare/v1.20.3...v1.20.4) (2026-09-13)

### Bug Fixes

* **api:** the version endpoint reports every pinned app ([5bef50d](https://github.com/hyperi-io/dfe-engine/commit/5bef50daa7aa71df84bc7d5ec0056f94983550e6))

## [1.20.3](https://github.com/hyperi-io/dfe-engine/compare/v1.20.2...v1.20.3) (2026-09-13)

### Bug Fixes

* **api:** the core landing refuses every verb the same way ([5698410](https://github.com/hyperi-io/dfe-engine/commit/5698410dbdc186fe8069d8f438d429cbd4dd52df))

## [1.20.2](https://github.com/hyperi-io/dfe-engine/compare/v1.20.1...v1.20.2) (2026-09-12)

### Bug Fixes

* **gitops:** bound every remote call the read path can wait on ([c9f6c7d](https://github.com/hyperi-io/dfe-engine/commit/c9f6c7dc6cf74b00a2a0fe5bb845027ac5882d7e))

## [1.20.1](https://github.com/hyperi-io/dfe-engine/compare/v1.20.0...v1.20.1) (2026-09-12)

### Bug Fixes

* **gitops:** give every replica one view of the deploy repo ([7575d13](https://github.com/hyperi-io/dfe-engine/commit/7575d13f251f12467db20ea992bb3d6eac653273)), closes [#361](https://github.com/hyperi-io/dfe-engine/issues/361)

## [1.20.0](https://github.com/hyperi-io/dfe-engine/compare/v1.19.37...v1.20.0) (2026-09-12)

### Features

* account changes ([#360](https://github.com/hyperi-io/dfe-engine/issues/360)) ([f50f732](https://github.com/hyperi-io/dfe-engine/commit/f50f7329190ea4189761e89acd409f85e9bf7e8a))

### Bug Fixes

* **appmgmt:** render each app's config where no chart does it ([#368](https://github.com/hyperi-io/dfe-engine/issues/368)) ([e7d6aba](https://github.com/hyperi-io/dfe-engine/commit/e7d6abaea967a15e668b6b0923cd6fe340ee3514))
* create a HyperDX source for each DFE source on deploy ([#364](https://github.com/hyperi-io/dfe-engine/issues/364)) ([96c7fae](https://github.com/hyperi-io/dfe-engine/commit/96c7fae3e9a0df969b66bea59db257e39d30a96d))
* drop the stale schemas gitlink so the release checkout survives ([8d26ad2](https://github.com/hyperi-io/dfe-engine/commit/8d26ad2cb90db69b58ccdebd16678f122868db56)), closes [#360](https://github.com/hyperi-io/dfe-engine/issues/360) [#367](https://github.com/hyperi-io/dfe-engine/issues/367)
* write the HyperDX source to every team, and read back where it landed ([#366](https://github.com/hyperi-io/dfe-engine/issues/366)) ([40f4e3e](https://github.com/hyperi-io/dfe-engine/commit/40f4e3e9cfeb45cc591858f77eecf89061fe9e5b))

## [1.19.37](https://github.com/hyperi-io/dfe-engine/compare/v1.19.36...v1.19.37) (2026-09-11)

### Bug Fixes

* seed a core source for the landing table ([#358](https://github.com/hyperi-io/dfe-engine/issues/358)) ([92d7dd1](https://github.com/hyperi-io/dfe-engine/commit/92d7dd149fc70093e98e19ba6a23f6a42e827604)), closes [#295](https://github.com/hyperi-io/dfe-engine/issues/295)
* take dfe-schemas 0.2.2 for sources/ ([#359](https://github.com/hyperi-io/dfe-engine/issues/359)) ([e0b316b](https://github.com/hyperi-io/dfe-engine/commit/e0b316bc5a47d9695ce221480c61b12cfc413db0))

## [1.19.36](https://github.com/hyperi-io/dfe-engine/compare/v1.19.35...v1.19.36) (2026-09-11)

### Bug Fixes

* **appmgmt:** refuse a source needing its own app where Compose cannot make one ([#356](https://github.com/hyperi-io/dfe-engine/issues/356)) ([ca635f7](https://github.com/hyperi-io/dfe-engine/commit/ca635f78a89f65fb15837994b96241f1fc7be523)), closes [dfe-docker#99](https://github.com/hyperi-io/dfe-docker/issues/99)
* **deps:** update dependency node to v24.20.0 ([#296](https://github.com/hyperi-io/dfe-engine/issues/296)) ([0c67bc7](https://github.com/hyperi-io/dfe-engine/commit/0c67bc764bf6ee70c30b6b9e7b4d1053a2c23550))

## [1.19.35](https://github.com/hyperi-io/dfe-engine/compare/v1.19.34...v1.19.35) (2026-09-10)

### Bug Fixes

* **docs:** the fetcher's ingest listener defaults off, and a Compose deployment applies no routing ([808e3b4](https://github.com/hyperi-io/dfe-engine/commit/808e3b4d55570fba6a3a7d70f14bb4b41059fa2f)), closes [#85](https://github.com/hyperi-io/dfe-engine/issues/85)

## [1.19.34](https://github.com/hyperi-io/dfe-engine/compare/v1.19.33...v1.19.34) (2026-09-10)

### Bug Fixes

* skip the routed flow shapes where nothing applies the routing ([9a4cff6](https://github.com/hyperi-io/dfe-engine/commit/9a4cff65626fff390536a79920dac2b69d3ed560))

## [1.19.33](https://github.com/hyperi-io/dfe-engine/compare/v1.19.32...v1.19.33) (2026-09-10)

### Bug Fixes

* a posted batch lands one row per element, and a fetched source is refused where nothing fetches ([66bf4b9](https://github.com/hyperi-io/dfe-engine/commit/66bf4b997e9fd0d88b0d8370287eb4a374d76f28)), closes [#72](https://github.com/hyperi-io/dfe-engine/issues/72)

## [1.19.32](https://github.com/hyperi-io/dfe-engine/compare/v1.19.31...v1.19.32) (2026-09-10)

### Bug Fixes

* **hunt-runner:** a fire stays owed until its watermark is written ([065691f](https://github.com/hyperi-io/dfe-engine/commit/065691f89b0094c0ad8a16f32e194281aacc9980)), closes [#350](https://github.com/hyperi-io/dfe-engine/issues/350)

## [1.19.31](https://github.com/hyperi-io/dfe-engine/compare/v1.19.30...v1.19.31) (2026-09-10)

### Bug Fixes

* refuse a direct source on a bus-bound deployment ([8dad447](https://github.com/hyperi-io/dfe-engine/commit/8dad4476b742912792879b3718d94237ad96ffe4)), closes [#341](https://github.com/hyperi-io/dfe-engine/issues/341)

## [1.19.30](https://github.com/hyperi-io/dfe-engine/compare/v1.19.29...v1.19.30) (2026-09-10)

### Bug Fixes

* **gitops:** a replica's push never overwrites another's ([e81f8bf](https://github.com/hyperi-io/dfe-engine/commit/e81f8bf7c4bc0ed9f083e0632bf9a63948a57310))

## [1.19.29](https://github.com/hyperi-io/dfe-engine/compare/v1.19.28...v1.19.29) (2026-09-10)

### Bug Fixes

* rename the scale-mesh profile to mesh ([#345](https://github.com/hyperi-io/dfe-engine/issues/345)) ([f8a54c5](https://github.com/hyperi-io/dfe-engine/commit/f8a54c5ebcd6b7647e81c4be6d5f916c5fda3b52)), closes [#265](https://github.com/hyperi-io/dfe-engine/issues/265)

## [1.19.28](https://github.com/hyperi-io/dfe-engine/compare/v1.19.27...v1.19.28) (2026-09-10)

### Bug Fixes

* **e2e:** drop a flow table on every replica of the cluster ([#342](https://github.com/hyperi-io/dfe-engine/issues/342)) ([9e9bad1](https://github.com/hyperi-io/dfe-engine/commit/9e9bad17af582e953815dd6fd055a09547b0b851))
* **gitops:** fast-forward the clone to the remote head before every publish ([#344](https://github.com/hyperi-io/dfe-engine/issues/344)) ([20852ae](https://github.com/hyperi-io/dfe-engine/commit/20852ae62d429d9bfc35305020ccbe28a0afed0e))

## [1.19.27](https://github.com/hyperi-io/dfe-engine/compare/v1.19.26...v1.19.27) (2026-09-10)

### Bug Fixes

* **e2e:** retry an ingest the receiver answers 5xx mid-roll ([#339](https://github.com/hyperi-io/dfe-engine/issues/339)) ([3e34c2a](https://github.com/hyperi-io/dfe-engine/commit/3e34c2a7a18f5aae361bd269f02843350df2af8d))
* seed a deployment's default app instances when the deploy repo carries none ([#340](https://github.com/hyperi-io/dfe-engine/issues/340)) ([9352c4a](https://github.com/hyperi-io/dfe-engine/commit/9352c4a610e806165e4fda9b7f3424a36cdc1c7a))

## [1.19.26](https://github.com/hyperi-io/dfe-engine/compare/v1.19.25...v1.19.26) (2026-09-10)

### Bug Fixes

* seed the library from the content the deploy mounts ([#337](https://github.com/hyperi-io/dfe-engine/issues/337)) ([fc85982](https://github.com/hyperi-io/dfe-engine/commit/fc859827a116d5aa61b840f2bd41b7e3847aeefd)), closes [#263](https://github.com/hyperi-io/dfe-engine/issues/263)

## [1.19.25](https://github.com/hyperi-io/dfe-engine/compare/v1.19.24...v1.19.25) (2026-09-10)

### Bug Fixes

* report what the deployment is, and what a source is doing ([#333](https://github.com/hyperi-io/dfe-engine/issues/333)) ([a84dd3a](https://github.com/hyperi-io/dfe-engine/commit/a84dd3a0e77ce00b84f874875e9d4631fb426cd8))

## [1.19.24](https://github.com/hyperi-io/dfe-engine/compare/v1.19.23...v1.19.24) (2026-09-09)

### Bug Fixes

* sense the cluster when a source deploy builds its DDL ([#336](https://github.com/hyperi-io/dfe-engine/issues/336)) ([9963f85](https://github.com/hyperi-io/dfe-engine/commit/9963f856177c63c1ab53ab54860ec6049b21db59))

## [1.19.23](https://github.com/hyperi-io/dfe-engine/compare/v1.19.22...v1.19.23) (2026-09-09)

### Bug Fixes

* correct what the engine says about matching, the loader port and the catalogue ([#334](https://github.com/hyperi-io/dfe-engine/issues/334)) ([69bb5cf](https://github.com/hyperi-io/dfe-engine/commit/69bb5cf965277b32f3c5e18d21285016601ea511)), closes [#335](https://github.com/hyperi-io/dfe-engine/issues/335)
* **e2e:** run every flow shape the direct transport carries ([10f6852](https://github.com/hyperi-io/dfe-engine/commit/10f6852e3433a11a6d16790f49b2e5614f7367f1))

## [1.19.22](https://github.com/hyperi-io/dfe-engine/compare/v1.19.21...v1.19.22) (2026-09-09)

### Bug Fixes

* **appmgmt:** the engine compiles the apps' routing at startup ([6bbeef6](https://github.com/hyperi-io/dfe-engine/commit/6bbeef6cc7c984191503c214c57a9826631e627c))

## [1.19.21](https://github.com/hyperi-io/dfe-engine/compare/v1.19.20...v1.19.21) (2026-09-09)

### Bug Fixes

* **auth:** retire the bootstrap admin once a real admin exists ([02903c0](https://github.com/hyperi-io/dfe-engine/commit/02903c001da5bdea86040a242a71f39e8bb434e0))

## [1.19.20](https://github.com/hyperi-io/dfe-engine/compare/v1.19.19...v1.19.20) (2026-09-09)

### Bug Fixes

* the catch-all source and landing table are main everywhere ([351baaa](https://github.com/hyperi-io/dfe-engine/commit/351baaa33a9c573135c304945cd62fd8d8851b21))

## [1.19.19](https://github.com/hyperi-io/dfe-engine/compare/v1.19.18...v1.19.19) (2026-09-09)

### Bug Fixes

* a compiled gRPC destination is an object with an endpoint, and the flows suite runs both transports ([2fb89db](https://github.com/hyperi-io/dfe-engine/commit/2fb89db18ff0be4d023a2cbbabc321bc08cd7fc7))

## [1.19.18](https://github.com/hyperi-io/dfe-engine/compare/v1.19.17...v1.19.18) (2026-09-09)

### Bug Fixes

* **setup:** break-glass is not the first user ([41286f2](https://github.com/hyperi-io/dfe-engine/commit/41286f2624195eac8ffc142d11194a5bab77b25f))
* **setup:** the wizard has no password-reset step ([37f4047](https://github.com/hyperi-io/dfe-engine/commit/37f4047a2710cf52e1a724232c49ba34c19dc4e0))
* the manifest carries the composition axes and the archiver takes either transport ([105344d](https://github.com/hyperi-io/dfe-engine/commit/105344d4f4a7a05cd14de726619452e00a88e254))

## [1.19.17](https://github.com/hyperi-io/dfe-engine/compare/v1.19.16...v1.19.17) (2026-09-09)

### Bug Fixes

* the manifest says where an app is offered and deployed, and a source answers its flow ([84ebb3e](https://github.com/hyperi-io/dfe-engine/commit/84ebb3e850f88ffb0223eed08e23424d6d989d17))

## [1.19.16](https://github.com/hyperi-io/dfe-engine/compare/v1.19.15...v1.19.16) (2026-09-09)

### Bug Fixes

* the source catalogue, offered from the transform that ships it ([1f0a38b](https://github.com/hyperi-io/dfe-engine/commit/1f0a38b0f7096ed9b4270c138c8e04b8bc185bfe))

## [1.19.15](https://github.com/hyperi-io/dfe-engine/compare/v1.19.14...v1.19.15) (2026-09-09)

### Bug Fixes

* mesh listener addressing, and vrl and vector carry direct ([3b79346](https://github.com/hyperi-io/dfe-engine/commit/3b793469ea9121adf0416b1873acf0ff9bf1e9a6))

## [1.19.14](https://github.com/hyperi-io/dfe-engine/compare/v1.19.13...v1.19.14) (2026-09-09)

### Bug Fixes

* **appmgmt:** compilers emit per transport; named routing blocks; manifest endpoints ([2866f5e](https://github.com/hyperi-io/dfe-engine/commit/2866f5ee2f256e0befc0f6d7e5c67583b558086c))

## [1.19.13](https://github.com/hyperi-io/dfe-engine/compare/v1.19.12...v1.19.13) (2026-09-09)

### Bug Fixes

* **api:** system version reports the stack from the deploy repo pins ([d03629a](https://github.com/hyperi-io/dfe-engine/commit/d03629acc0e8f897acb4aba2a3a5a253a2196130))
* **source:** a source declares its transport, transform variant, archive and fetcher routes ([436dbdc](https://github.com/hyperi-io/dfe-engine/commit/436dbdc2315349dc89a82abb83f6a31691a00127)), closes [#315](https://github.com/hyperi-io/dfe-engine/issues/315)

## [1.19.12](https://github.com/hyperi-io/dfe-engine/compare/v1.19.11...v1.19.12) (2026-09-08)

### Bug Fixes

* **sources:** a source is receiver-based or fetcher-based, and a deploy delivers its routing ([92fb103](https://github.com/hyperi-io/dfe-engine/commit/92fb103c6d96fb3522cf7b4e2c83333632a8f9c7)), closes [#244](https://github.com/hyperi-io/dfe-engine/issues/244)

## [1.19.11](https://github.com/hyperi-io/dfe-engine/compare/v1.19.10...v1.19.11) (2026-09-08)

### Bug Fixes

* **deps:** dfe-schemas 0.2.1, the time-series tables take the deployment retention ([d3bc46f](https://github.com/hyperi-io/dfe-engine/commit/d3bc46f0b56ed9cbd6838cd7be3d451c3ea6d677))

## [1.19.10](https://github.com/hyperi-io/dfe-engine/compare/v1.19.9...v1.19.10) (2026-09-08)

### Bug Fixes

* **schema:** deployment default ttl for every time-series table ([8a82383](https://github.com/hyperi-io/dfe-engine/commit/8a82383b3fbed96669b3fda0e382457dec8c54f3)), closes [#308](https://github.com/hyperi-io/dfe-engine/issues/308)

## [1.19.9](https://github.com/hyperi-io/dfe-engine/compare/v1.19.8...v1.19.9) (2026-09-08)

### Bug Fixes

* **auth:** guard the spec version, the admin rotation and the changeme predicate ([45b1c33](https://github.com/hyperi-io/dfe-engine/commit/45b1c33002c76cb85fd635b70548b636f10fd517)), closes [#301](https://github.com/hyperi-io/dfe-engine/issues/301)
* **oidc:** hand the browser back to the console after an idp login ([6d87957](https://github.com/hyperi-io/dfe-engine/commit/6d87957885e62d8af8e5c1416f4457c8cc39de16)), closes [#245](https://github.com/hyperi-io/dfe-engine/issues/245)
* rename the landing table default to main ([#303](https://github.com/hyperi-io/dfe-engine/issues/303)) ([4f7ac4c](https://github.com/hyperi-io/dfe-engine/commit/4f7ac4c9cdbaf85fa879b3fef99bd2e5f5ef2e5e))
* resolve the oidc fixture login from env in the e2e conftest ([824ed28](https://github.com/hyperi-io/dfe-engine/commit/824ed287a92daf44c506498b4bd24761c5267758))

## [1.19.8](https://github.com/hyperi-io/dfe-engine/compare/v1.19.7...v1.19.8) (2026-09-07)

### Bug Fixes

* **auth:** seed admin and break-glass from the store and refuse changeme outside dev ([462d175](https://github.com/hyperi-io/dfe-engine/commit/462d175288d0a937accf0d2de9eab4761b61d053)), closes [#233](https://github.com/hyperi-io/dfe-engine/issues/233) [#77](https://github.com/hyperi-io/dfe-engine/issues/77) [#206](https://github.com/hyperi-io/dfe-engine/issues/206)
* carry the landing table setting through to the DDL ([#299](https://github.com/hyperi-io/dfe-engine/issues/299)) ([2d5c595](https://github.com/hyperi-io/dfe-engine/commit/2d5c5953e99e604749c2d597f5b4fb048e587da5)), closes [#297](https://github.com/hyperi-io/dfe-engine/issues/297)

## [1.19.7](https://github.com/hyperi-io/dfe-engine/compare/v1.19.6...v1.19.7) (2026-09-05)

### Bug Fixes

* **sigma:** propagation and alert links report review-required instead of claiming success ([#293](https://github.com/hyperi-io/dfe-engine/issues/293)) ([bac1cdd](https://github.com/hyperi-io/dfe-engine/commit/bac1cddad81c3eac12d82ce8284be162c0ffe59e)), closes [#287](https://github.com/hyperi-io/dfe-engine/issues/287)

## [1.19.6](https://github.com/hyperi-io/dfe-engine/compare/v1.19.5...v1.19.6) (2026-09-05)

### Bug Fixes

* **api:** trust the configured proxies for forwarded proto, and report the real auth mode ([#291](https://github.com/hyperi-io/dfe-engine/issues/291)) ([2a24070](https://github.com/hyperi-io/dfe-engine/commit/2a24070df6be1a5a304c326a93459a0430665832)), closes [#289](https://github.com/hyperi-io/dfe-engine/issues/289) [#290](https://github.com/hyperi-io/dfe-engine/issues/290)

## [1.19.5](https://github.com/hyperi-io/dfe-engine/compare/v1.19.4...v1.19.5) (2026-09-04)

### Bug Fixes

* **gitops:** scrub the clone's remote credentials, surface hunt write outcomes, and finish the configured admin name ([#287](https://github.com/hyperi-io/dfe-engine/issues/287)) ([5203193](https://github.com/hyperi-io/dfe-engine/commit/520319364dc92ecf5ec548455d0c339ce5de59d4)), closes [282-#286](https://github.com/hyperi-io/282-/issues/286)

## [1.19.4](https://github.com/hyperi-io/dfe-engine/compare/v1.19.3...v1.19.4) (2026-09-04)

### Bug Fixes

* **setup:** measure break-glass rotation against the configured bootstrap password ([#286](https://github.com/hyperi-io/dfe-engine/issues/286)) ([7db7db0](https://github.com/hyperi-io/dfe-engine/commit/7db7db0cae23bcf91a11b1845f2f7329a993633f)), closes [#284](https://github.com/hyperi-io/dfe-engine/issues/284) [#235](https://github.com/hyperi-io/dfe-engine/issues/235)

## [1.19.3](https://github.com/hyperi-io/dfe-engine/compare/v1.19.2...v1.19.3) (2026-09-04)

### Bug Fixes

* **hunts:** run-now writes through the API's ClickHouse client, and gitops pushes stop logging the token ([#285](https://github.com/hyperi-io/dfe-engine/issues/285)) ([7889af7](https://github.com/hyperi-io/dfe-engine/commit/7889af72a528f39d39928eae285f0c4d7ef3e2ca))

## [1.19.2](https://github.com/hyperi-io/dfe-engine/compare/v1.19.1...v1.19.2) (2026-09-04)

### Bug Fixes

* **auth:** read the break-glass admin name and password from the environment ([#284](https://github.com/hyperi-io/dfe-engine/issues/284)) ([d3d9a1f](https://github.com/hyperi-io/dfe-engine/commit/d3d9a1fccf08a16f62523647ca256cc2fa9ddfe5))
* **hunts:** hunts status reports runner liveness from a heartbeat ([#283](https://github.com/hyperi-io/dfe-engine/issues/283)) ([3788592](https://github.com/hyperi-io/dfe-engine/commit/3788592cafb9ba39e9e31e90aa61b2ff8022c76e)), closes [#284](https://github.com/hyperi-io/dfe-engine/issues/284)

## [1.19.1](https://github.com/hyperi-io/dfe-engine/compare/v1.19.0...v1.19.1) (2026-09-04)

### Bug Fixes

* **hunts:** commit hunts and rules to the deploy repo when gitops is on ([#282](https://github.com/hyperi-io/dfe-engine/issues/282)) ([cf99c67](https://github.com/hyperi-io/dfe-engine/commit/cf99c67aff060b0fe74f6b4ebde7814585189582)), closes [dfe-infra#213](https://github.com/hyperi-io/dfe-infra/issues/213) [#281](https://github.com/hyperi-io/dfe-engine/issues/281) [hyperi-io/dfe-infra#212](https://github.com/hyperi-io/dfe-infra/issues/212)
* **tests:** stub the segment in the standing-stream tests so they stop killing xdist workers ([#281](https://github.com/hyperi-io/dfe-engine/issues/281)) ([a52727e](https://github.com/hyperi-io/dfe-engine/commit/a52727e9aba2caeb3a6dc91811d3d9ab0391a03b))

## [1.19.0](https://github.com/hyperi-io/dfe-engine/compare/v1.18.0...v1.19.0) (2026-09-04)

### Features

* **hunts:** per-hunt run visibility and a working run-now ([#279](https://github.com/hyperi-io/dfe-engine/issues/279)) ([97da403](https://github.com/hyperi-io/dfe-engine/commit/97da403b30ea3239bc98b57d3fe84839959fbe0f)), closes [#242](https://github.com/hyperi-io/dfe-engine/issues/242) [#237](https://github.com/hyperi-io/dfe-engine/issues/237) [#238](https://github.com/hyperi-io/dfe-engine/issues/238) [#280](https://github.com/hyperi-io/dfe-engine/issues/280) [#273](https://github.com/hyperi-io/dfe-engine/issues/273)

### Bug Fixes

* **kafka:** create a source's topics instead of relying on broker auto-create ([#238](https://github.com/hyperi-io/dfe-engine/issues/238)) ([2a80b0a](https://github.com/hyperi-io/dfe-engine/commit/2a80b0a94e790784089be20e1821a31afc1787ec)), closes [#97](https://github.com/hyperi-io/dfe-engine/issues/97) [#97](https://github.com/hyperi-io/dfe-engine/issues/97)
* make the chart dials reachable and stop emitting defaults the apps reject ([#242](https://github.com/hyperi-io/dfe-engine/issues/242)) ([973015d](https://github.com/hyperi-io/dfe-engine/commit/973015d850104b963db5831bda19577e2222c0a1)), closes [#116](https://github.com/hyperi-io/dfe-engine/issues/116)
* **source:** name the common-header profile that exists, and make the filebeat E2E honest ([#237](https://github.com/hyperi-io/dfe-engine/issues/237)) ([1aaaf8e](https://github.com/hyperi-io/dfe-engine/commit/1aaaf8ebc1fc38f3ca3bd31aaa6bf8e3416aa587)), closes [dfe-loader#127](https://github.com/hyperi-io/dfe-loader/issues/127) [dfe-loader#127](https://github.com/hyperi-io/dfe-loader/issues/127) [dfe-loader#127](https://github.com/hyperi-io/dfe-loader/issues/127)
* **tests:** find the checkout's .env from a worktree, and say when ClickHouse falls back to local docker ([#280](https://github.com/hyperi-io/dfe-engine/issues/280)) ([e9ba253](https://github.com/hyperi-io/dfe-engine/commit/e9ba253d78c569e9da473e30b54e23ef2a8acd13))

## [1.18.0](https://github.com/hyperi-io/dfe-engine/compare/v1.17.13...v1.18.0) (2026-09-04)

### Features

* add endpoint for delete schema version ([#243](https://github.com/hyperi-io/dfe-engine/issues/243)) ([ce578f5](https://github.com/hyperi-io/dfe-engine/commit/ce578f5c1014d98b579f3f1a45cac6dc497cf0e3))

### Bug Fixes

* **auth:** read X-Forwarded-For only behind a trusted proxy ([#268](https://github.com/hyperi-io/dfe-engine/issues/268)) ([1cb8055](https://github.com/hyperi-io/dfe-engine/commit/1cb8055c0115dd7667c02de471ecac3caf37fab3)), closes [#263](https://github.com/hyperi-io/dfe-engine/issues/263)
* **auth:** write auth.login.denied where the credential is refused ([#267](https://github.com/hyperi-io/dfe-engine/issues/267)) ([d40e908](https://github.com/hyperi-io/dfe-engine/commit/d40e90834a37e71b913efe4148e2a11169c9d2d8)), closes [#274](https://github.com/hyperi-io/dfe-engine/issues/274) [#260](https://github.com/hyperi-io/dfe-engine/issues/260) [#264](https://github.com/hyperi-io/dfe-engine/issues/264) [#259](https://github.com/hyperi-io/dfe-engine/issues/259) [#266](https://github.com/hyperi-io/dfe-engine/issues/266) [#258](https://github.com/hyperi-io/dfe-engine/issues/258) [#268](https://github.com/hyperi-io/dfe-engine/issues/268) [#269](https://github.com/hyperi-io/dfe-engine/issues/269) [#261](https://github.com/hyperi-io/dfe-engine/issues/261)
* **auth:** write auth.login.success on a credential exchange, not on every request ([#258](https://github.com/hyperi-io/dfe-engine/issues/258)) ([db29299](https://github.com/hyperi-io/dfe-engine/commit/db2929996320b3fd1e5b35bdec5874705dbd7151))
* **chart:** let the code's TLS default govern instead of disabling verification ([#251](https://github.com/hyperi-io/dfe-engine/issues/251)) ([645d631](https://github.com/hyperi-io/dfe-engine/commit/645d631e87e78ba786d69a2afa9baccab29e3308))
* **docker:** refresh the runtime base digest to the current python:3.12-slim ([#247](https://github.com/hyperi-io/dfe-engine/issues/247)) ([c28647f](https://github.com/hyperi-io/dfe-engine/commit/c28647f64d4bbd81e7b57e60af7d0080c671d950)), closes [#36](https://github.com/hyperi-io/dfe-engine/issues/36)
* drop the stale schemas gitlink left behind when the submodule went ([#278](https://github.com/hyperi-io/dfe-engine/issues/278)) ([6ad8bc2](https://github.com/hyperi-io/dfe-engine/commit/6ad8bc2d301cceac5a24e80966b9d58a48d7a569)), closes [#267](https://github.com/hyperi-io/dfe-engine/issues/267)
* **e2e:** probe the typed source table the way its schema allows ([dfcf75e](https://github.com/hyperi-io/dfe-engine/commit/dfcf75e9c7fe3ad0c5864a83ca40b02b0ffed748))
* **hunts:** compile a hunt's rules into the query the runner runs ([#276](https://github.com/hyperi-io/dfe-engine/issues/276)) ([6b204ab](https://github.com/hyperi-io/dfe-engine/commit/6b204abb7acb6414a0e295ed3a596dec2948c94c)), closes [#272](https://github.com/hyperi-io/dfe-engine/issues/272)
* **hunts:** stop requiring global_target_table_name, which nothing consumes ([#260](https://github.com/hyperi-io/dfe-engine/issues/260)) ([fd58593](https://github.com/hyperi-io/dfe-engine/commit/fd58593edbba523806e95df576697d790d1c4278))
* **jit:** log a refused or failed HyperDX invite instead of swallowing it ([#275](https://github.com/hyperi-io/dfe-engine/issues/275)) ([0be75cb](https://github.com/hyperi-io/dfe-engine/commit/0be75cbd38d62c2f754b2cbeada2b040026b2baa))
* **jit:** schedule the HyperDX invite on the running loop, or say it was skipped ([#269](https://github.com/hyperi-io/dfe-engine/issues/269)) ([cac3c14](https://github.com/hyperi-io/dfe-engine/commit/cac3c145e1206a461b2f6d27a61a90002c72af2e)), closes [#262](https://github.com/hyperi-io/dfe-engine/issues/262)
* **rules:** parse rule SQL as ClickHouse instead of grepping for keywords ([#277](https://github.com/hyperi-io/dfe-engine/issues/277)) ([01112db](https://github.com/hyperi-io/dfe-engine/commit/01112db5dc4b5099c03150cd4241cfcd4018524c))
* **services:** drop the auto_init block dfe-loader has no field for ([5dfe443](https://github.com/hyperi-io/dfe-engine/commit/5dfe443e02004022b7db73de2f98ac6ace9a8524))
* setup flow remove admin env set ([#250](https://github.com/hyperi-io/dfe-engine/issues/250)) ([92d143a](https://github.com/hyperi-io/dfe-engine/commit/92d143a230fd4350ce9981804ea7c584a38ce237))
* **source:** accept every catalogued transform engine instead of a literal vector/wasm list ([#264](https://github.com/hyperi-io/dfe-engine/issues/264)) ([56f4a30](https://github.com/hyperi-io/dfe-engine/commit/56f4a30e29a55f175ea3bc6351914d218df3d098))

## [1.17.13](https://github.com/hyperi-io/dfe-engine/compare/v1.17.12...v1.17.13) (2026-08-31)

### Bug Fixes

* **e2e:** probe the filebeat table with queries that can actually match ([d19b47a](https://github.com/hyperi-io/dfe-engine/commit/d19b47ac2e4d2ac04894dd4345eb27dd654d90ae))
* **e2e:** wrap the corpus with tags as a list, not a map ([3cf9e71](https://github.com/hyperi-io/dfe-engine/commit/3cf9e712bf9153263846e8ecb8bddbe829ae1ca9))
* **gitcrud:** build a commit subject that fits, instead of raising ([e5d4fe9](https://github.com/hyperi-io/dfe-engine/commit/e5d4fe9088940ab7121811bcaa238f02dc626e3d))
* gitignore the agent working dirs and the kubectl cache ([4cbbbb9](https://github.com/hyperi-io/dfe-engine/commit/4cbbbb9bd8e03a36cdc5cf0cb82d40259f746826))
* **governance:** one storage vocabulary, and a reload verdict that knows the operator ([ec2bf58](https://github.com/hyperi-io/dfe-engine/commit/ec2bf58a284011a627a6284c8229d938c2fe10bd))
* **loader:** emit the routing contract dfe-loader actually implements ([46974c5](https://github.com/hyperi-io/dfe-engine/commit/46974c58533c3bb60e307e44373a89918ad4e8bf))
* **schema:** consume dfe-schemas as a version-pinned wheel, drop the submodule ([c67f2c9](https://github.com/hyperi-io/dfe-engine/commit/c67f2c9c4ec90031a9dbfa1ae1d2b8ac0211268c))
* the app surface hands out the revision an If-Match write needs ([8ca2e91](https://github.com/hyperi-io/dfe-engine/commit/8ca2e9141ba02c21c3e4f5692114367654daa641))
* **yaml:** never fold a scalar, so stored file bodies survive a rewrite ([077a49b](https://github.com/hyperi-io/dfe-engine/commit/077a49b9a008a641838b396a4f6e362573f9c55e))

## [1.17.12](https://github.com/hyperi-io/dfe-engine/compare/v1.17.11...v1.17.12) (2026-08-30)

### Bug Fixes

* a versioned artefact library, stored as real files in git ([26f8fa9](https://github.com/hyperi-io/dfe-engine/commit/26f8fa98066bd092483b65877992182a6c6436bd))
* e2e seeds for the source, library and components UI areas ([5227598](https://github.com/hyperi-io/dfe-engine/commit/52275983be9e6751737c0ec047a57e1c8c826267))
* enrichment tables are a file set like any other ([c1d85dd](https://github.com/hyperi-io/dfe-engine/commit/c1d85dd1baf7637c47828ea4e13fbf054abb6faa))
* generic app-management layer over the deploy overlay ([8162910](https://github.com/hyperi-io/dfe-engine/commit/816291056f3d7d9555815f17b3f5360443300b1a))
* **governance:** lock the clickhouse tiered dials like every other storage choice ([22ee44f](https://github.com/hyperi-io/dfe-engine/commit/22ee44ff4322841434a6ed557dfcd47627b24a98))
* guard the backing-service dials, and let a KEDA-off app set its count ([46927a4](https://github.com/hyperi-io/dfe-engine/commit/46927a4386dfb535b4e4a0f7336d32b296c74af0))
* infra_admin can run the dry run it is meant to author ([feff12b](https://github.com/hyperi-io/dfe-engine/commit/feff12bf6bddbf4d04edf928d5961c78f944b8fb))
* quote the grouping query's table reference like every other sink ([7df4d0f](https://github.com/hyperi-io/dfe-engine/commit/7df4d0fbef3b0707b1d0536808fac580816f70d2))
* quote the identifiers the DDL generator emits ([6ee723d](https://github.com/hyperi-io/dfe-engine/commit/6ee723d22321b4e71e40d2803794d71509710c11))
* reflect the app catalogue, and remediate the review findings ([01cbf4d](https://github.com/hyperi-io/dfe-engine/commit/01cbf4df9d212fa7fd8b5df1e11b3e489295fd31))
* refuse a post-deploy storage-model change, and show what was declared ([13d4d6e](https://github.com/hyperi-io/dfe-engine/commit/13d4d6ecff081e2d788bf2dfcf1e566fe37b07bb))
* reset_all clears the substrate overlay it was leaving behind ([af0a71e](https://github.com/hyperi-io/dfe-engine/commit/af0a71edf2c6091f4e9c03cfd089f81fca781146))
* run a transform over real events before committing it ([ba11431](https://github.com/hyperi-io/dfe-engine/commit/ba114316211341039148b34bb082cdf0224e3ce1))
* seeding the break-glass admin persists it, so setup can finish ([f42b3df](https://github.com/hyperi-io/dfe-engine/commit/f42b3df12e122ed166f9b5ec0158c0ce8d3f42a4))
* source names are DNS-1123 labels, and the source guard fires ([f461630](https://github.com/hyperi-io/dfe-engine/commit/f46163036ba506de63348e5874d1fdd008185f6b))
* source routing now reaches the app that has to obey it ([c6668e6](https://github.com/hyperi-io/dfe-engine/commit/c6668e6c0f79559d46da943be989f34d53db9672))
* the duplicate-source workflow test uses a legal name ([836bd74](https://github.com/hyperi-io/dfe-engine/commit/836bd740aba9d876be615f6b537aefedac857475))
* validate the Vector shape the app actually loads ([e864b09](https://github.com/hyperi-io/dfe-engine/commit/e864b09afafe6dd1f1ffed1d1650a60abc3a682b))

## [1.17.11](https://github.com/hyperi-io/dfe-engine/compare/v1.17.10...v1.17.11) (2026-08-27)

### Bug Fixes

* version check on by default via the releases endpoint ([0d00257](https://github.com/hyperi-io/dfe-engine/commit/0d00257b59792f97c01be43cd80d5d76cc6b192a))

## [1.17.10](https://github.com/hyperi-io/dfe-engine/compare/v1.17.9...v1.17.10) (2026-08-27)

### Bug Fixes

* scalo 2.29.18 + startup version check, schemas submodule to retention head ([4f33bc9](https://github.com/hyperi-io/dfe-engine/commit/4f33bc9ec35bebf68cb790a549b6182d9fe3de62))

## [1.17.9](https://github.com/hyperi-io/dfe-engine/compare/v1.17.8...v1.17.9) (2026-08-27)

### Bug Fixes

* **governance:** tenant fence on by default, retention aligned to the partition ([#219](https://github.com/hyperi-io/dfe-engine/issues/219)) ([ed6bb1a](https://github.com/hyperi-io/dfe-engine/commit/ed6bb1abf4cb5febc7efcc13df1fce6e9ae1e952))
* **rules:** build a hyperdx rule from the view's SQL, not a caller's string ([#218](https://github.com/hyperi-io/dfe-engine/issues/218)) ([fe401f1](https://github.com/hyperi-io/dfe-engine/commit/fe401f1b507659abe0edfbdd5391fa51e6a3ed42)), closes [dfe-hyperdx#49](https://github.com/hyperi-io/dfe-hyperdx/issues/49)

## [1.17.8](https://github.com/hyperi-io/dfe-engine/compare/v1.17.7...v1.17.8) (2026-08-26)

### Bug Fixes

* **bootstrap:** re-seed schemas when the marker names another engine version ([#217](https://github.com/hyperi-io/dfe-engine/issues/217)) ([3fdd4ef](https://github.com/hyperi-io/dfe-engine/commit/3fdd4efb147079ff22654952ec73fb35bbe90c52))

## [1.17.7](https://github.com/hyperi-io/dfe-engine/compare/v1.17.6...v1.17.7) (2026-08-26)

### Bug Fixes

* **schema:** read the otel and engine-state tables from dfe-schemas ([#214](https://github.com/hyperi-io/dfe-engine/issues/214)) ([5adc138](https://github.com/hyperi-io/dfe-engine/commit/5adc138122f0616235ef9d8e35294c207f64dacb))

## [1.17.6](https://github.com/hyperi-io/dfe-engine/compare/v1.17.5...v1.17.6) (2026-08-26)

### Bug Fixes

* **schema:** stop the query-log archive loading the API's settings too ([#213](https://github.com/hyperi-io/dfe-engine/issues/213)) ([667b329](https://github.com/hyperi-io/dfe-engine/commit/667b3290785f730851dd68697a765c47f5fec3d0))

## [1.17.5](https://github.com/hyperi-io/dfe-engine/compare/v1.17.4...v1.17.5) (2026-08-25)

### Bug Fixes

* **schema:** find the schemas the image ships, from any process in it ([#212](https://github.com/hyperi-io/dfe-engine/issues/212)) ([7c1317d](https://github.com/hyperi-io/dfe-engine/commit/7c1317d31f28bc29d04401cbd4efcc5a6a9fcf42))

## [1.17.4](https://github.com/hyperi-io/dfe-engine/compare/v1.17.3...v1.17.4) (2026-08-25)

### Bug Fixes

* **schema:** stop dfe-schema loading the API's settings ([#211](https://github.com/hyperi-io/dfe-engine/issues/211)) ([5246e0a](https://github.com/hyperi-io/dfe-engine/commit/5246e0a7e288289de636cd5feed6533bce769463))

## [1.17.3](https://github.com/hyperi-io/dfe-engine/compare/v1.17.2...v1.17.3) (2026-08-25)

### Bug Fixes

* **schema:** one DDL writer, one database, and a dfe-schema entry point ([#210](https://github.com/hyperi-io/dfe-engine/issues/210)) ([83a29f1](https://github.com/hyperi-io/dfe-engine/commit/83a29f13f502e235e60c5fb0617e3b6e120335fd))

## [1.17.2](https://github.com/hyperi-io/dfe-engine/compare/v1.17.1...v1.17.2) (2026-08-23)

### Bug Fixes

* **deps:** adopt scalo 2.29.16 -- log format derives from otel presence ([#205](https://github.com/hyperi-io/dfe-engine/issues/205)) ([35f6572](https://github.com/hyperi-io/dfe-engine/commit/35f6572d13d75e7bd657ebeece6641ee488487e6))

## [1.17.1](https://github.com/hyperi-io/dfe-engine/compare/v1.17.0...v1.17.1) (2026-08-23)

### Bug Fixes

* **deps:** adopt scalo 2.29.15 so [metrics] carries the OTel SDK ([8e3a4ce](https://github.com/hyperi-io/dfe-engine/commit/8e3a4ce63cbc98cb0efa6267b1877a532a1771b8))
* **docs:** correct engine JWKS path and issuer in LOCAL-DEV ([c5ed201](https://github.com/hyperi-io/dfe-engine/commit/c5ed2015f9de0763fb2592422648778ca83ddae7))

## [1.16.3](https://github.com/hyperi-io/dfe-engine/compare/v1.16.2...v1.16.3) (2026-08-20)

### Bug Fixes

* **auth:** reconcile named seed accounts on every boot ([#192](https://github.com/hyperi-io/dfe-engine/issues/192)) ([c6bc8de](https://github.com/hyperi-io/dfe-engine/commit/c6bc8dec6d26d332ff7dd750d6ee77bfba399f4d)), closes [#106](https://github.com/hyperi-io/dfe-engine/issues/106)

## [1.16.2](https://github.com/hyperi-io/dfe-engine/compare/v1.16.1...v1.16.2) (2026-08-20)

### Bug Fixes

* **auth:** flexible attributes on users and groups, sensitive kept separate ([#191](https://github.com/hyperi-io/dfe-engine/issues/191)) ([8cebcda](https://github.com/hyperi-io/dfe-engine/commit/8cebcdaa077fae207ea714bd746039d13355ae7e))

## [1.16.1](https://github.com/hyperi-io/dfe-engine/compare/v1.16.0...v1.16.1) (2026-08-20)

### Bug Fixes

* **auth:** document-store default for users/groups; git only for break-glass ([940377e](https://github.com/hyperi-io/dfe-engine/commit/940377e3068376aa713d7c1ce2a791cf971f55c5))
* **auth:** persist break-glass account changes to the deploy repo ([f0034bc](https://github.com/hyperi-io/dfe-engine/commit/f0034bcf147ef8f677a37b56b1c458286a241a33)), closes [#188](https://github.com/hyperi-io/dfe-engine/issues/188)

## [1.16.0](https://github.com/hyperi-io/dfe-engine/compare/v1.15.1...v1.16.0) (2026-08-20)

### Features

* **rules:** create a hunt rule from a HyperDX view (POST /rules/from-hyperdx) ([#183](https://github.com/hyperi-io/dfe-engine/issues/183)) ([86585f5](https://github.com/hyperi-io/dfe-engine/commit/86585f5705ec4e05ee4fa787a991bedb922b42ed))

## [1.15.1](https://github.com/hyperi-io/dfe-engine/compare/v1.15.0...v1.15.1) (2026-08-19)

### Bug Fixes

* **governance:** reconcile reasserts CH passwords, otel db->dfe, dex issuer backout ([aa0247f](https://github.com/hyperi-io/dfe-engine/commit/aa0247f0bdde7e61db54cc813bdb4bff1c095a26))

## [1.15.0](https://github.com/hyperi-io/dfe-engine/compare/v1.14.1...v1.15.0) (2026-08-19)

### Features

* **auth:** FerretDB-backed account store and reusable document layer ([9888ec0](https://github.com/hyperi-io/dfe-engine/commit/9888ec0b5c5ef93691c3bf4dd9a96b5d6f5b459d))

### Bug Fixes

* **hyperdx:** scope-aware query:execute gate so an org_viewer gets its connection ([2240256](https://github.com/hyperi-io/dfe-engine/commit/224025616af48dfd55ddd5ab317452b0cea0a376))

## [1.14.1](https://github.com/hyperi-io/dfe-engine/compare/v1.14.0...v1.14.1) (2026-08-19)

### Bug Fixes

* adopt scalo 2.29.14 so the collector endpoint the charts set is honoured ([d75d0ca](https://github.com/hyperi-io/dfe-engine/commit/d75d0caa3a4239f59914205d8b5202a2633ac7a0))
* **deps:** update dependency node to v24.19.0 ([#134](https://github.com/hyperi-io/dfe-engine/issues/134)) ([7bb1c59](https://github.com/hyperi-io/dfe-engine/commit/7bb1c592ac15109f99c0d953e4b218f34d3880cd))

## [1.14.0](https://github.com/hyperi-io/dfe-engine/compare/v1.13.0...v1.14.0) (2026-08-18)

## [1.13.0](https://github.com/hyperi-io/dfe-engine/compare/v1.12.0...v1.13.0) (2026-08-18)

## [1.12.0](https://github.com/hyperi-io/dfe-engine/compare/v1.11.4...v1.12.0) (2026-08-18)

## [1.11.4](https://github.com/hyperi-io/dfe-engine/compare/v1.11.3...v1.11.4) (2026-08-17)

## [1.11.3](https://github.com/hyperi-io/dfe-engine/compare/v1.11.2...v1.11.3) (2026-08-17)

## [1.11.2](https://github.com/hyperi-io/dfe-engine/compare/v1.11.1...v1.11.2) (2026-08-17)

## [1.11.1](https://github.com/hyperi-io/dfe-engine/compare/v1.11.0...v1.11.1) (2026-08-04)

## [1.11.0](https://github.com/hyperi-io/dfe-engine/compare/v1.10.7...v1.11.0) (2026-08-03)

# [1.8.0](https://github.com/hyperi-io/dfe-engine/compare/v1.7.3...v1.8.0) (2026-04-15)


### Bug Fixes

* address review findings — typed responses, path naming, auth gap ([34366d1](https://github.com/hyperi-io/dfe-engine/commit/34366d1c809b5df6c0f0a5882f5639363dfe9d64))
* allowlist example API key format in gitleaks config ([ff70edd](https://github.com/hyperi-io/dfe-engine/commit/ff70edd50fe4fa05ea712d5cf489a3c1f27568c9))
* **cel:** use bare CurrentUser annotation, FastAPI rejects Depends() default ([bd439d3](https://github.com/hyperi-io/dfe-engine/commit/bd439d3bd0c84a24ff14363c0faf3dd15e2b607c))
* migrate argo_rbac.py to use RoleConfig instead of DEFAULT_ROLE_PERMISSIONS ([2c5d1bc](https://github.com/hyperi-io/dfe-engine/commit/2c5d1bcfa5fe1588875e5197fc046d4c8d843aef))
* remove deprecated LocalAuthSettings and update remaining references ([4135a4e](https://github.com/hyperi-io/dfe-engine/commit/4135a4ebf32641edf4213c8cd0171837ee016ee8))
* remove pyarrow dependency — query module uses native JSON ([5ec23e3](https://github.com/hyperi-io/dfe-engine/commit/5ec23e383aae10d50728e4a70a1c9b7c65b34866))
* resolve ruff lint warnings in test files ([f78dd0e](https://github.com/hyperi-io/dfe-engine/commit/f78dd0e9842eaed99889d5de66f6057f2e2c379e))
* wire Google and Okta adapters into get_adapter() factory ([b049e41](https://github.com/hyperi-io/dfe-engine/commit/b049e41c7be2065f3ebb1d6efee7352b041e8dd3))


### Features

* add account, group, and API key CRUD REST endpoints ([c882c3c](https://github.com/hyperi-io/dfe-engine/commit/c882c3c8cb6e69ed82ae280f4cfb0d7d37bd264d))
* add AccountStore with YAML-backed account CRUD and bcrypt passwords ([46db7af](https://github.com/hyperi-io/dfe-engine/commit/46db7afd64c15869c9214d975a520a86a0763a7c))
* add APIKeyStore with SHA-256 hashed API keys and prefix format ([f133e57](https://github.com/hyperi-io/dfe-engine/commit/f133e573ce47c2ede16df0a576b586f8c06cedfb))
* add CLI subcommands for account, group, and API key management ([013414c](https://github.com/hyperi-io/dfe-engine/commit/013414cddb783d437e570fa6274af3b76e6e9c1c))
* add CLI subcommands for account, group, and API key management ([302d05c](https://github.com/hyperi-io/dfe-engine/commit/302d05c3b5676f7f92a3cf28d34e2c439230fc38))
* add ConnectionRegistry with multi-tenant CH custom settings pattern ([3c8baf4](https://github.com/hyperi-io/dfe-engine/commit/3c8baf4d23082eb5627305467843975d68021897))
* add dedicated_database and internal metadata to Org model ([cab11d8](https://github.com/hyperi-io/dfe-engine/commit/cab11d89f5ea219c3f7c785dd96fde6654ef37b1))
* add delete_team and update_connection to HyperDXClient ([1951c69](https://github.com/hyperi-io/dfe-engine/commit/1951c69e151de69977c7e612054c682bea635012))
* add Entra ID adapter for Graph API group resolution ([41fe5f6](https://github.com/hyperi-io/dfe-engine/commit/41fe5f6d375358468f937bacd1cacc46f5521e07))
* add external, source_provider, last_login_at to Account model ([198e2ce](https://github.com/hyperi-io/dfe-engine/commit/198e2ce543dd7e8704b94430768048a376d24fc2))
* add Google Workspace adapter for Admin SDK group resolution ([a77b04d](https://github.com/hyperi-io/dfe-engine/commit/a77b04dcd251126f87fef2fd9a205516ead85b99))
* add GroupStore with YAML-backed group CRUD and role resolution ([6440c47](https://github.com/hyperi-io/dfe-engine/commit/6440c47379889bd8e3120a577dccf49b8aa0edea))
* add HyperDX user-to-team membership via invite API ([1a525e2](https://github.com/hyperi-io/dfe-engine/commit/1a525e2e2e87ebcc76c6775015df50764658d94b))
* add JitProvisioner for shadow account creation on first OIDC login ([a319603](https://github.com/hyperi-io/dfe-engine/commit/a3196034f6407b6917c19c52cd8d07ff48f3dae1))
* add OIDC group sync runner ([7ee0cca](https://github.com/hyperi-io/dfe-engine/commit/7ee0ccae5b1d2f68fe07c814b6cbaa6169220779))
* add OIDC header and API key auth paths to get_current_user() ([3fe8f66](https://github.com/hyperi-io/dfe-engine/commit/3fe8f6630ce309352243b8752c29b8cb762bb399))
* add OIDC provider CRUD REST API and CLI subcommands ([9bfb7f4](https://github.com/hyperi-io/dfe-engine/commit/9bfb7f494d56741ecd05c9196d384981a73a575d))
* add OIDCGroupAdapter ABC and GenericAdapter ([5506d81](https://github.com/hyperi-io/dfe-engine/commit/5506d8128d2567724d0998173f258dd4919d849d))
* add OIDCProvider and GroupInfo models ([8ba6912](https://github.com/hyperi-io/dfe-engine/commit/8ba6912199254c991f17551601f7897296bfa8bf))
* add OIDCProviderRegistry with YAML-backed CRUD ([3fe81e3](https://github.com/hyperi-io/dfe-engine/commit/3fe81e31bce8bf54ddf25bef28cc2839f26d1753))
* add Okta adapter stub ([99f1788](https://github.com/hyperi-io/dfe-engine/commit/99f1788cff21121f63df22b2f7d9439a76b7f990))
* add org_ids to Group model for org membership mapping ([bb2174f](https://github.com/hyperi-io/dfe-engine/commit/bb2174ffe8c9582316b82939adb81e96871d428b))
* add OrgChProvisioner for dedicated database provisioning ([9f05a5e](https://github.com/hyperi-io/dfe-engine/commit/9f05a5e841542767cef52a8054ae9225496a427d))
* add OrgLifecycleManager for org lifecycle orchestration ([dfb8762](https://github.com/hyperi-io/dfe-engine/commit/dfb876217aafdb20298368f60d69c58a4155ae7a))
* add OrgRegistry, HyperDXClient, and coverage tests for Phase 3-4 ([c15b88d](https://github.com/hyperi-io/dfe-engine/commit/c15b88d069ede531c20b0f4212d930582e707655))
* add Phase 3 operational routers (tasks, queries, hunts, pipeline) ([a0c3da7](https://github.com/hyperi-io/dfe-engine/commit/a0c3da7f759f60b9c36257d9243daea2a3e753ba))
* add Phase 4 discovery + analytics routers (discovery, sigma, schemas) ([aa47790](https://github.com/hyperi-io/dfe-engine/commit/aa4779054ecf440a3ea948611490835ad9ce0b39))
* add RoleConfig with YAML roles and wildcard permission matching ([07bae45](https://github.com/hyperi-io/dfe-engine/commit/07bae456a5f1d7e16ba1d98eb2c8c540841b1773))
* add schema-less service surface discovery with metrics manifest ([a027697](https://github.com/hyperi-io/dfe-engine/commit/a0276972a77fa3312eef7c895dc29ce3de0910a1))
* add SOC2 audit events for org provisioning and JIT accounts ([179c534](https://github.com/hyperi-io/dfe-engine/commit/179c534c217657df363564e4a98756a63e85b272))
* add SOC2 audit logging via OTel structured log events ([c851d2e](https://github.com/hyperi-io/dfe-engine/commit/c851d2e84391099ddd917b7759e6b16f867b8832))
* add source_provider field to Group model for OIDC sync tracking ([c1577b7](https://github.com/hyperi-io/dfe-engine/commit/c1577b7e0f7bef195f5339e54ed24235435c3710))
* bootstrap auth stores, rewrite LocalAuthProvider, wire into app lifespan ([92ce0b8](https://github.com/hyperi-io/dfe-engine/commit/92ce0b834d5c49e0080aea6ec3856ca9f137e2e2))
* **cel,transport_filter:** UI helpers for CEL validation and transport filter config ([a02942b](https://github.com/hyperi-io/dfe-engine/commit/a02942b496926ce0ee531277cd2ea78de9045e8e))
* Phase 5 — regenerate OpenAPI spec (75 paths) + UI API guide ([33ae25e](https://github.com/hyperi-io/dfe-engine/commit/33ae25e916d5f78bc3b89e379457f08b3d937a75))
* refactor authorize() to use RoleConfig, migrate auth tests to new role names ([97ba046](https://github.com/hyperi-io/dfe-engine/commit/97ba04672d1198f9d66972ebe15e4bfdf88ba7b6))
* SOC2 audit remediation — wire audit_resource_change into all mutating endpoints ([3f2b7c8](https://github.com/hyperi-io/dfe-engine/commit/3f2b7c80cd6370d1f0ef76044049b3f26df02ee0))
* wire JIT provisioning into OIDC auth path ([d526a8e](https://github.com/hyperi-io/dfe-engine/commit/d526a8eb82eb51af72def2c49179729fdf24f675))
* wire OrgLifecycleManager into orgs API + app lifespan ([7455503](https://github.com/hyperi-io/dfe-engine/commit/7455503a6ab70cbe6cbc013bb07471473c7bc88b))

## [1.7.3](https://github.com/hyperi-io/dfe-engine/compare/v1.7.2...v1.7.3) (2026-03-30)


### Bug Fixes

* drop unused deps and vendor deep_merge to remove deepmerge ([12d2446](https://github.com/hyperi-io/dfe-engine/commit/12d24467095f4468c529bfb0b825698ba1538884))
* replace python-jose with PyJWT to eliminate ecdsa CVE exposure ([597edf4](https://github.com/hyperi-io/dfe-engine/commit/597edf4789e6fcc182df488410aa6a9f5a35de86)), closes [#4](https://github.com/hyperi-io/dfe-engine/issues/4)

## [1.7.2](https://github.com/hyperi-io/dfe-engine/compare/v1.7.1...v1.7.2) (2026-03-30)


### Bug Fixes

* adopt hyperi_pylib health probes for K8s ([5c8a02f](https://github.com/hyperi-io/dfe-engine/commit/5c8a02fd351cebeac1ba2cc59add094fbd8c6d52))

## [1.7.1](https://github.com/hyperi-io/dfe-engine/compare/v1.7.0...v1.7.1) (2026-03-29)


### Bug Fixes

* patch pyasn1 CVE and set pip-audit to warn for unfixable CVEs ([0d39106](https://github.com/hyperi-io/dfe-engine/commit/0d39106bcc0e26fce321983b18166916aeb6ad74))

## [1.6.9](https://github.com/hyperi-io/dfe-engine/compare/v1.6.8...v1.6.9) (2026-03-29)


### Bug Fixes

* add build.type app to CI config ([630fbcc](https://github.com/hyperi-io/dfe-engine/commit/630fbcc20b5689533d8e92f6abde59f127f45947))
* add ruff I,UP,N,PT,RUF,PIE,T20 rules, pydocstyle config ([097bf1f](https://github.com/hyperi-io/dfe-engine/commit/097bf1fd2435510a7ea7fde6db2f0d5a0884bec8))
* lower coverage threshold to 70% (current: 75%, target: 80%) ([5edc45e](https://github.com/hyperi-io/dfe-engine/commit/5edc45ec90649c5ca0d3f4325a58ea7950b4874d))
* migrate to single-branch CI and bump pylib to 2.25 ([782f439](https://github.com/hyperi-io/dfe-engine/commit/782f439b23e0f828cf57cd27ba82e0caa61e325c))
* remove TEMP test ignores, handled by hyperi-ci two-tier quality ([80dd2a1](https://github.com/hyperi-io/dfe-engine/commit/80dd2a1da1099fdbcfa504abd6620bd4d856ff66))
* resolve ruff violations for full-repo CI check ([16774e1](https://github.com/hyperi-io/dfe-engine/commit/16774e1897b79c42762195c1ea7f9037963cb14c))
* restore test rule ignores pending hyperi-ci two-tier release ([c982ab1](https://github.com/hyperi-io/dfe-engine/commit/c982ab1fc27cab2b6843681a5dcb657cf6283b91))
* restructure tests per testing standards ([b65517b](https://github.com/hyperi-io/dfe-engine/commit/b65517b04d80bef76f5f4f97626a05c4c365bb3f))
* set min_coverage to 70% in CI config (overrides hyperi-ci 80% default) ([6f26b8d](https://github.com/hyperi-io/dfe-engine/commit/6f26b8de1ff94eb41db557e5512fb683401ac71e))
* shrink ruff ignore list, test rules handled by hyperi-ci ([37f3506](https://github.com/hyperi-io/dfe-engine/commit/37f3506125c0da306529201cc5a9b50efa278079))
* trigger CI on push to release branch ([e5a978d](https://github.com/hyperi-io/dfe-engine/commit/e5a978dfff9c0bcac14c183113b148e3c5ac1e2e))
* update license to BUSL-1.1 and harden clickhouse queries ([9d1365d](https://github.com/hyperi-io/dfe-engine/commit/9d1365d46c33fa73f4f0eb1a0078f547d8390cc0))

## [1.6.9-dev.4](https://github.com/hyperi-io/dfe-engine/compare/v1.6.9-dev.3...v1.6.9-dev.4) (2026-03-24)


### Bug Fixes

* lower coverage threshold to 70% (current: 75%, target: 80%) ([5edc45e](https://github.com/hyperi-io/dfe-engine/commit/5edc45ec90649c5ca0d3f4325a58ea7950b4874d))
* remove TEMP test ignores, handled by hyperi-ci two-tier quality ([80dd2a1](https://github.com/hyperi-io/dfe-engine/commit/80dd2a1da1099fdbcfa504abd6620bd4d856ff66))
* restructure tests per testing standards ([b65517b](https://github.com/hyperi-io/dfe-engine/commit/b65517b04d80bef76f5f4f97626a05c4c365bb3f))
* set min_coverage to 70% in CI config (overrides hyperi-ci 80% default) ([6f26b8d](https://github.com/hyperi-io/dfe-engine/commit/6f26b8de1ff94eb41db557e5512fb683401ac71e))
* trigger CI on push to release branch ([e5a978d](https://github.com/hyperi-io/dfe-engine/commit/e5a978dfff9c0bcac14c183113b148e3c5ac1e2e))

## [1.6.9-dev.3](https://github.com/hyperi-io/dfe-engine/compare/v1.6.9-dev.2...v1.6.9-dev.3) (2026-03-22)


### Bug Fixes

* restore test rule ignores pending hyperi-ci two-tier release ([c982ab1](https://github.com/hyperi-io/dfe-engine/commit/c982ab1fc27cab2b6843681a5dcb657cf6283b91))
* shrink ruff ignore list, test rules handled by hyperi-ci ([37f3506](https://github.com/hyperi-io/dfe-engine/commit/37f3506125c0da306529201cc5a9b50efa278079))

## [1.6.9-dev.2](https://github.com/hyperi-io/dfe-engine/compare/v1.6.9-dev.1...v1.6.9-dev.2) (2026-03-21)


### Bug Fixes

* add ruff I,UP,N,PT,RUF,PIE,T20 rules, pydocstyle config ([097bf1f](https://github.com/hyperi-io/dfe-engine/commit/097bf1fd2435510a7ea7fde6db2f0d5a0884bec8))
* resolve ruff violations for full-repo CI check ([16774e1](https://github.com/hyperi-io/dfe-engine/commit/16774e1897b79c42762195c1ea7f9037963cb14c))

## [1.6.9-dev.1](https://github.com/hyperi-io/dfe-engine/compare/v1.6.8...v1.6.9-dev.1) (2026-03-16)


### Bug Fixes

* add build.type app to CI config ([630fbcc](https://github.com/hyperi-io/dfe-engine/commit/630fbcc20b5689533d8e92f6abde59f127f45947))

## [1.6.8](https://github.com/hyperi-io/dfe-engine/compare/v1.6.7...v1.6.8) (2026-03-10)


### Bug Fixes

* add WASM transform endpoints and update hyperi-pylib to 2.24.3 ([23e408d](https://github.com/hyperi-io/dfe-engine/commit/23e408de72631ebacaf05492443d3038bde3b23f))

## [1.6.7](https://github.com/hyperi-io/dfe-engine/compare/v1.6.6...v1.6.7) (2026-03-10)


### Bug Fixes

* add http extra to hyperi-pylib dep for AsyncHttpClient/HttpClient ([b930d39](https://github.com/hyperi-io/dfe-engine/commit/b930d39e8b045ca4e29c549e78b2de33020ada18))

## [1.6.6](https://github.com/hyperi-io/dfe-engine/compare/v1.6.5...v1.6.6) (2026-03-09)


### Bug Fixes

* clarify publish target comment in hyperi-ci config ([75a7eb7](https://github.com/hyperi-io/dfe-engine/commit/75a7eb7154496256d22fdf8c1c0c93f02bd789ad))

## [1.6.5](https://github.com/hyperi-io/dfe-engine/compare/v1.6.4...v1.6.5) (2026-03-09)


### Bug Fixes

* set ty to warn in hyperi-ci config ([d179f9e](https://github.com/hyperi-io/dfe-engine/commit/d179f9e3c06b658709ac0223c7cba0bdec4de5ba))

## [1.6.4](https://github.com/hyperi-io/dfe-engine/compare/v1.6.3...v1.6.4) (2026-03-09)


### Bug Fixes

* pass JFROG_USERNAME secret to CI workflow ([089a2a9](https://github.com/hyperi-io/dfe-engine/commit/089a2a966d4578d3b208fa2df94be93615bb136d))

## [1.6.3](https://github.com/hyperi-io/dfe-engine/compare/v1.6.2...v1.6.3) (2026-03-09)


### Bug Fixes

* move bandit B104 skip to config, pip_audit back to blocking ([b11fdf2](https://github.com/hyperi-io/dfe-engine/commit/b11fdf2dcd76648fafdba88569b05bd8a9d63408))

## [1.6.2](https://github.com/hyperi-io/dfe-engine/compare/v1.6.1...v1.6.2) (2026-03-09)


### Bug Fixes

* register requires_schemas pytest marker in pyproject.toml ([a2939cf](https://github.com/hyperi-io/dfe-engine/commit/a2939cf58add988cac2004977d81c7ab523771e7))

## [1.6.1](https://github.com/hyperi-io/dfe-engine/compare/v1.6.0...v1.6.1) (2026-03-09)


### Bug Fixes

* remove old ci submodule (replaced by hyperi-ci) ([e054275](https://github.com/hyperi-io/dfe-engine/commit/e054275737cb32ddd248865c179e7e56a2504e72))
* simplify sdist excludes, hyperi-ci handles common dirs now ([3787fb3](https://github.com/hyperi-io/dfe-engine/commit/3787fb395e4eb4f80964a769ba6dc5100ac2965e))

# [1.6.0](https://github.com/hyperi-io/dfe-engine/compare/v1.5.0...v1.6.0) (2026-03-09)


### Bug Fixes

* add nosec B104 for 0.0.0.0 bind address ([9f4e174](https://github.com/hyperi-io/dfe-engine/commit/9f4e17465d616c464f66ec4f61f8f810824482eb))
* add transform-vrl ServicePlugin [skip ci] ([8c2b185](https://github.com/hyperi-io/dfe-engine/commit/8c2b1859c58ce9f34fef8f5a45704a5894b656b2))
* align transform-vrl config model with Rust schema [skip ci] ([d48daba](https://github.com/hyperi-io/dfe-engine/commit/d48daba9f891d13aa6e064390066fafcc790e35d))
* apply ruff format to all source and test files ([d24cf98](https://github.com/hyperi-io/dfe-engine/commit/d24cf9884649c2c7f767e0af96be2cc7d17b4728))
* containerise dfe-engine API server with Dockerfile and Helm chart ([b91fa89](https://github.com/hyperi-io/dfe-engine/commit/b91fa8940087be78edb7fb4f10f14ffe95553e82))
* exclude tool/submodule dirs from sdist build ([283f0ae](https://github.com/hyperi-io/dfe-engine/commit/283f0ae37a12e5ec63562efcc3deec4f0903473d))
* migrate CI to hyperi-ci reusable workflows ([583c1cc](https://github.com/hyperi-io/dfe-engine/commit/583c1ccdd7cafb4a1dbe7c32959b6efe28cc9ecf))
* pin cryptography>=46.0.5 to address CVE (subgroup attack on SECT curves) [skip ci] ([6893bc3](https://github.com/hyperi-io/dfe-engine/commit/6893bc392ef1842de5fde6b2b6880af0e070ec1a))
* resolve ruff lint errors and update deps to latest ([7df88a1](https://github.com/hyperi-io/dfe-engine/commit/7df88a19dd6684a897e9ee0788db71640f62149a))
* set semgrep to warn mode for false positives ([faaf01e](https://github.com/hyperi-io/dfe-engine/commit/faaf01e8a58a450fe557075f70a2ad23d19bb029))
* skip schema tests when submodule not checked out ([8cd7ee6](https://github.com/hyperi-io/dfe-engine/commit/8cd7ee6a296f16f4da09235aff16818bc5b4352c))


### Features

* adaptive hunt scheduling (REFRESH AFTER) + EXPLAIN plan capture ([cbde751](https://github.com/hyperi-io/dfe-engine/commit/cbde7515ff8a3e40f198fffe05fc36eb98cc33c0))
* add dfe-schemas submodule, wire SchemaLoader resolution chain ([ebe9cb3](https://github.com/hyperi-io/dfe-engine/commit/ebe9cb3621bbb0e65222d9e425eda92abdaf106f))
* add field mapping layer — FieldMap model, registry, resolver (Phase 1) ([8761e3e](https://github.com/hyperi-io/dfe-engine/commit/8761e3e7da58baee927ae6a1e438ba365c5f4a01))
* add HuntResultSchema + RuleRewriter for dynamic hunt output ([2debc7d](https://github.com/hyperi-io/dfe-engine/commit/2debc7d559a3a1a1292ad32aa06c4f1158b5ac36))
* add SchemaManager for schema version write operations ([b8012a2](https://github.com/hyperi-io/dfe-engine/commit/b8012a2f919fdb005c9ad4e7a9cb0d0e9603a1c6))
* add ViewGenerator and generic view DDL (field mapping Phase 2+3) ([6ec3491](https://github.com/hyperi-io/dfe-engine/commit/6ec349151605f3da7fbec02abd2a00aa716f78f4))
* Apprise alert system, alert grouping + cooldown, pylib audit ([c24cf31](https://github.com/hyperi-io/dfe-engine/commit/c24cf31f5c46f8e51f190eb750eaa3809da879c5))
* DDLFileWriter — auto-generate reference DDL SQL to schemas/ddl/ ([f6f68a2](https://github.com/hyperi-io/dfe-engine/commit/f6f68a26eed6fd216ff80ae4a65efc7478874b87))
* dfe-devex config submodule + DFE_CONFIG_DIR auto-resolution ([e4fc41c](https://github.com/hyperi-io/dfe-engine/commit/e4fc41c00576d0401a8ac0d64dea3439f92381f9))
* FastAPI layer (Phases 1-2.5), hunts improvements, CEL, AI module, schema-less registries [skip ci] ([a98171f](https://github.com/hyperi-io/dfe-engine/commit/a98171f4cb48d27b9089c1d4cc4e4840c81d3db2)), closes [hi#perf](https://github.com/hi/issues/perf)
* hunt source wiring, rule model, expression validator, execution profiles ([932f5db](https://github.com/hyperi-io/dfe-engine/commit/932f5db138818337804ec52aa5fdc594aaea9c2e))
* implement HuntEngine daemon thread + even load spreading ([250ac27](https://github.com/hyperi-io/dfe-engine/commit/250ac27f112db03854bc171c94f5d13d179055ce))
* integrate field mapping into schema compiler (Phase 4) ([6becc28](https://github.com/hyperi-io/dfe-engine/commit/6becc28c289eb153752b4bf543db7d59fbd2d833))
* local auth provider — three fixed accounts for simple deploy + break-glass ([d25efdb](https://github.com/hyperi-io/dfe-engine/commit/d25efdb501bb8e99b19652ab4670915e49bf9aca))
* query fingerprinting, concurrency limits, resource hog detection, backpressure, validator update, alerts-as-source ([5efd2b4](https://github.com/hyperi-io/dfe-engine/commit/5efd2b4f8deba998dae6c250008b300f42a0bfe3))
* refactor SigmaSourceMapper to use FieldMapRegistry (Phase 5) ([3976d08](https://github.com/hyperi-io/dfe-engine/commit/3976d082c67de438cf41068f645ae29388e7c546))
* schema versioning — version tree format + expr/comment separation ([d4c83f6](https://github.com/hyperi-io/dfe-engine/commit/d4c83f6c8d54c6c1f1f07cce7a9d63fb58c58620))

# [1.5.0](https://github.com/hyperi-io/dfe-engine/compare/v1.4.0...v1.5.0) (2026-03-01)


### Features

* implement WBS Phases 1-8c — Source model, schema v2, helm compiler, Argo CD ([69d860c](https://github.com/hyperi-io/dfe-engine/commit/69d860cf6cb70dc417e762d094e83711926a71ea))

# [1.4.0](https://github.com/hyperi-io/dfe-engine/compare/v1.3.71...v1.4.0) (2026-02-28)


### Features

* add abstract service plugin layer with 6 service types ([d38e22c](https://github.com/hyperi-io/dfe-engine/commit/d38e22cf1f8a1c92cdbad81f56bb0713842d820b))
* add services module with YAML-backed config registry ([aea3c60](https://github.com/hyperi-io/dfe-engine/commit/aea3c60f24a3005dff7e3358307d50771e77ff23))
* rename hs-pylib to hyperi-pylib for HyperI rebrand ([bbc39be](https://github.com/hyperi-io/dfe-engine/commit/bbc39be02a160c6d0d915bca147fbf75dec208c6))
* replace query registry with ClickHouse parameterized views ([ab15177](https://github.com/hyperi-io/dfe-engine/commit/ab151770b7eed91098d36c7febfaf3c25cee48ac))


### BREAKING CHANGES

* All imports changed from hs_pylib to hyperi_pylib.

- Update dependency from hs-pylib to hyperi-pylib in pyproject.toml
- Rename all Python imports from hs_pylib to hyperi_pylib
- Update brand references from HyperSec to HyperI in docs/comments
- Update author/email to HyperI Team / dev@hyperi.io

## [1.3.71](https://github.com/hyperi-io/dfe-engine/compare/v1.3.70...v1.3.71) (2026-02-18)


### Bug Fixes

* Point to hyperi ([d004180](https://github.com/hyperi-io/dfe-engine/commit/d004180d363cd6a4cbd8eee3e6e6f8e3c8a11c11))

## [1.3.70](https://github.com/hyperi-io/dfe-engine/compare/v1.3.69...v1.3.70) (2026-02-17)


### Bug Fixes

* Move old resources to deprecated (now submodule) and add in type mapping ([2088a83](https://github.com/hyperi-io/dfe-engine/commit/2088a839ec3bcc1329190a67f0e8ae9deab1a6f1))

## [1.3.69](https://github.com/hyperi-io/dfe-engine/compare/v1.3.68...v1.3.69) (2026-02-16)


### Bug Fixes

* Mega unit tests for combined dataframe ([516f7e8](https://github.com/hyperi-io/dfe-engine/commit/516f7e8a7f720c2c7ca18cb5fb440bec9705892b))

## [1.3.68](https://github.com/hyperi-io/dfe-engine/compare/v1.3.67...v1.3.68) (2026-02-14)


### Bug Fixes

* Need to check NA now ([82e42f2](https://github.com/hyperi-io/dfe-engine/commit/82e42f2b246de74423717050a8f332a2d5810dd1))

## [1.3.67](https://github.com/hyperi-io/dfe-engine/compare/v1.3.66...v1.3.67) (2026-02-14)


### Bug Fixes

* Missing pass through of variable ([a93b862](https://github.com/hyperi-io/dfe-engine/commit/a93b8624bf18323e58f51658a829044c3316f598))

## [1.3.66](https://github.com/hyperi-io/dfe-engine/compare/v1.3.65...v1.3.66) (2026-02-14)


### Bug Fixes

* Small bug in duplicates of derived schema sub + moving to all unique values ([d6645d0](https://github.com/hyperi-io/dfe-engine/commit/d6645d0ae8a6281382eac5ec492ff7d4beb10740))

## [1.3.65](https://github.com/hyperi-io/dfe-engine/compare/v1.3.64...v1.3.65) (2026-02-14)


### Bug Fixes

* Adding types to schema fields ([60fe08e](https://github.com/hyperi-io/dfe-engine/commit/60fe08ef9c35b62d2e705178617b390396c0bb1c))

## [1.3.64](https://github.com/hyperi-io/dfe-engine/compare/v1.3.63...v1.3.64) (2026-02-13)


### Bug Fixes

* Allowing dataframe debugs to show 100 rows ([12514c9](https://github.com/hyperi-io/dfe-engine/commit/12514c902e21fb2cfad6564146918a5d403bd0ec))

## [1.3.63](https://github.com/hyperi-io/dfe-engine/compare/v1.3.62...v1.3.63) (2026-02-13)


### Bug Fixes

* Small bug with unaccessed var ([b7174d5](https://github.com/hyperi-io/dfe-engine/commit/b7174d5be50216eca4bf40743211246c8e310a77))

## [1.3.62](https://github.com/hyperi-io/dfe-engine/compare/v1.3.61...v1.3.62) (2026-02-13)


### Bug Fixes

* Meta schema fields now part of combine df ([dc1f0da](https://github.com/hyperi-io/dfe-engine/commit/dc1f0da1e7eb7d6e5b3eaa1cd8c6194f3de67550))

## [1.3.61](https://github.com/hyperi-io/dfe-engine/compare/v1.3.60...v1.3.61) (2026-02-13)


### Bug Fixes

* Initial push of duplicate checking in schemas ([99a1167](https://github.com/hyperi-io/dfe-engine/commit/99a1167f2e40ef25846a3eb11eed7dfc1758fc2d))

## [1.3.60](https://github.com/hyperi-io/dfe-engine/compare/v1.3.59...v1.3.60) (2026-02-10)


### Bug Fixes

* Adding new idea of PK to schemas ([afc5c77](https://github.com/hyperi-io/dfe-engine/commit/afc5c774d11526436d72e434a3f689d1049ae3ec))

## [1.3.59](https://github.com/hyperi-io/dfe-engine/compare/v1.3.58...v1.3.59) (2026-02-10)


### Bug Fixes

* Derived schemas now tested and loaded via function ([7539fcf](https://github.com/hyperi-io/dfe-engine/commit/7539fcfd79bc1c0393747c4963a2119eeb3c9531))

## [1.3.58](https://github.com/hypersec-io/dfe-engine/compare/v1.3.57...v1.3.58) (2026-02-09)


### Bug Fixes

* Some better error handling ([392ff22](https://github.com/hypersec-io/dfe-engine/commit/392ff2228230baf6acb758386debc6d103da7b01))

## [1.3.57](https://github.com/hypersec-io/dfe-engine/compare/v1.3.56...v1.3.57) (2026-02-09)


### Bug Fixes

* Updated some exception raises ([e43619c](https://github.com/hypersec-io/dfe-engine/commit/e43619cce28256ce787604409d7db1996218a399))

## [1.3.56](https://github.com/hypersec-io/dfe-engine/compare/v1.3.55...v1.3.56) (2026-02-09)


### Bug Fixes

* Some updates to custom exceptions ([dc089c7](https://github.com/hypersec-io/dfe-engine/commit/dc089c7291c4a98e556a6b24ff659517a50b0d88))

## [1.3.55](https://github.com/hypersec-io/dfe-engine/compare/v1.3.54...v1.3.55) (2026-02-09)


### Bug Fixes

* Allow list of errors to be presented when various issues with schema ([e9a61f3](https://github.com/hypersec-io/dfe-engine/commit/e9a61f308cccb10bda606a7a95925cff8cf8994b))

## [1.3.54](https://github.com/hypersec-io/dfe-engine/compare/v1.3.53...v1.3.54) (2026-02-09)


### Bug Fixes

* New constraints on meta/CH/type maps as well as easy to edit required fields ([1cc9298](https://github.com/hypersec-io/dfe-engine/commit/1cc92982c146e40e430e1ad7c780bbfe7773fead))
* New tests to support new column definitions - removed __init__ from coverage as well as internal functions ([68949f4](https://github.com/hypersec-io/dfe-engine/commit/68949f4bb1320f6a35ded83af57a2aec0c0da1e5))

## [1.3.53](https://github.com/hypersec-io/dfe-engine/compare/v1.3.52...v1.3.53) (2026-02-06)


### Bug Fixes

* Non compulsory meta schema read tests ([f873528](https://github.com/hypersec-io/dfe-engine/commit/f873528c0da6afed045b44809722e34cab264e4a))

## [1.3.52](https://github.com/hypersec-io/dfe-engine/compare/v1.3.51...v1.3.52) (2026-02-06)


### Bug Fixes

* New tests + data resources added as a submodule ([45a9e94](https://github.com/hypersec-io/dfe-engine/commit/45a9e94272910ced0bf43bfd0b70e663173374b8))
* New tests and submodule of data resources ([f312c51](https://github.com/hypersec-io/dfe-engine/commit/f312c5164999ef39a4ab56cb718c56c9ab3edaf1))

## [1.3.51](https://github.com/hypersec-io/dfe-engine/compare/v1.3.50...v1.3.51) (2026-02-03)


### Bug Fixes

* Fixed config with expanduser ([d1cbc0c](https://github.com/hypersec-io/dfe-engine/commit/d1cbc0ccb1591222d416e0a1e7df475d52a35532))

## [1.3.50](https://github.com/hypersec-io/dfe-engine/compare/v1.3.49...v1.3.50) (2026-02-03)


### Bug Fixes

* Minor config debug ([e154ae6](https://github.com/hypersec-io/dfe-engine/commit/e154ae677912e5db21ca9733e52e5d00a4710db8))

## [1.3.49](https://github.com/hypersec-io/dfe-engine/compare/v1.3.48...v1.3.49) (2026-02-03)


### Bug Fixes

* Small update to config ([f685e8c](https://github.com/hypersec-io/dfe-engine/commit/f685e8cfcdf05485cbe98408eb33f16c32da93bd))

## [1.3.48](https://github.com/hypersec-io/dfe-engine/compare/v1.3.47...v1.3.48) (2026-02-03)


### Bug Fixes

* Updates to config and CH DDL builder ([7489695](https://github.com/hypersec-io/dfe-engine/commit/74896951293073af4aa0e319e736de51f536a09a))

## [1.3.47](https://github.com/hypersec-io/dfe-engine/compare/v1.3.46...v1.3.47) (2026-02-03)


### Bug Fixes

* using loc on the df to re assign json ([636d576](https://github.com/hypersec-io/dfe-engine/commit/636d5760543c4b33c84d5d6635ebc2a01048e481))

## [1.3.46](https://github.com/hypersec-io/dfe-engine/compare/v1.3.45...v1.3.46) (2026-02-03)


### Bug Fixes

* Move JSON identification to utils ([a2b7e71](https://github.com/hypersec-io/dfe-engine/commit/a2b7e711404c74d2d090a89d9ec3269bf9885208))

## [1.3.45](https://github.com/hypersec-io/dfe-engine/compare/v1.3.44...v1.3.45) (2026-02-03)


### Bug Fixes

* Added new JSON mapping control ([483b6cb](https://github.com/hypersec-io/dfe-engine/commit/483b6cb8ab9b851519eca8d7ec93814568bbe0d9))

## [1.3.44](https://github.com/hypersec-io/dfe-engine/compare/v1.3.43...v1.3.44) (2026-02-03)


### Bug Fixes

* Unique identification pre info generation ([8e3580e](https://github.com/hypersec-io/dfe-engine/commit/8e3580ec5645c0b47c2222b9bfdc46e201d32b1f))

## [1.3.43](https://github.com/hypersec-io/dfe-engine/compare/v1.3.42...v1.3.43) (2026-02-03)


### Bug Fixes

* Forgot to add the schemas ([d7fa65a](https://github.com/hypersec-io/dfe-engine/commit/d7fa65aea8e4a50e07a6bdcd6292431665e71e85))

## [1.3.42](https://github.com/hypersec-io/dfe-engine/compare/v1.3.41...v1.3.42) (2026-02-03)


### Bug Fixes

* Duplicate check before object create ([dd183b4](https://github.com/hypersec-io/dfe-engine/commit/dd183b47a368910a335c39a873999e7d0c44d650))

## [1.3.41](https://github.com/hypersec-io/dfe-engine/compare/v1.3.40...v1.3.41) (2026-02-03)


### Bug Fixes

* Updates to the schema build ([cacf4ca](https://github.com/hypersec-io/dfe-engine/commit/cacf4ca8f372d6219e1964190d284fcea7cc62fe))

## [1.3.40](https://github.com/hypersec-io/dfe-engine/compare/v1.3.39...v1.3.40) (2026-02-03)


### Bug Fixes

* New CH DDL generator ([3a1b848](https://github.com/hypersec-io/dfe-engine/commit/3a1b848d1b0d39dfc1746b2238423aa58047c194))

## [1.3.39](https://github.com/hypersec-io/dfe-engine/compare/v1.3.38...v1.3.39) (2026-02-03)


### Bug Fixes

* Checking duplicate schemas ([33134d6](https://github.com/hypersec-io/dfe-engine/commit/33134d6711d88657c42c0a769e73403089081570))

## [1.3.38](https://github.com/hypersec-io/dfe-engine/compare/v1.3.37...v1.3.38) (2026-02-03)


### Bug Fixes

* Init error str as empty ([47d79b6](https://github.com/hypersec-io/dfe-engine/commit/47d79b62bc7d70c551254f3c3b72b580c5fde8d8))

## [1.3.37](https://github.com/hypersec-io/dfe-engine/compare/v1.3.36...v1.3.37) (2026-02-03)


### Bug Fixes

* New exception when no schemas to build ([80174c3](https://github.com/hypersec-io/dfe-engine/commit/80174c3f046081462377a663ece523d8eb5d9148))

## [1.3.36](https://github.com/hypersec-io/dfe-engine/compare/v1.3.35...v1.3.36) (2026-02-03)


### Bug Fixes

* Forcing paths to be path objs with no home tldr ([f2e0a05](https://github.com/hypersec-io/dfe-engine/commit/f2e0a0586af575fd5a071efe36edfcfcc7f2bdb2))

## [1.3.35](https://github.com/hypersec-io/dfe-engine/compare/v1.3.34...v1.3.35) (2026-01-29)


### Bug Fixes

* Initial commit for new schema builder with tests ([5b26374](https://github.com/hypersec-io/dfe-engine/commit/5b26374a60dba84cd853be833f78ee2cfa5ebf18))

## [1.3.34](https://github.com/hypersec-io/dfe-engine/compare/v1.3.33...v1.3.34) (2026-01-27)


### Bug Fixes

* New exception for unrequired config key ([1fc2b8a](https://github.com/hypersec-io/dfe-engine/commit/1fc2b8a2258f62edab32627c8d3a8f0713969a41))

## [1.3.33](https://github.com/hypersec-io/dfe-engine/compare/v1.3.32...v1.3.33) (2026-01-27)


### Bug Fixes

* Updating get to return None ([4dc2d6d](https://github.com/hypersec-io/dfe-engine/commit/4dc2d6d79be434d69abb4ebd50cbb373410f0bde))

## [1.3.32](https://github.com/hypersec-io/dfe-engine/compare/v1.3.31...v1.3.32) (2026-01-27)


### Bug Fixes

* Updates for complex key not found in get ([d4b853d](https://github.com/hypersec-io/dfe-engine/commit/d4b853d199c98bd6842265468ef5ea33971d6e7b))

## [1.3.31](https://github.com/hypersec-io/dfe-engine/compare/v1.3.30...v1.3.31) (2026-01-27)


### Bug Fixes

* New targets exception for when user tries to add non required key ([5b3422d](https://github.com/hypersec-io/dfe-engine/commit/5b3422d1847b36fefd61f34e7a718e0fe015fcc3))

## [1.3.30](https://github.com/hypersec-io/dfe-engine/compare/v1.3.29...v1.3.30) (2026-01-26)


### Bug Fixes

* Updated exception name and removed stray print ([dca0c55](https://github.com/hypersec-io/dfe-engine/commit/dca0c5550d7459903eb9ceb46c74f8de3fd19b82))

## [1.3.29](https://github.com/hypersec-io/dfe-engine/compare/v1.3.28...v1.3.29) (2026-01-24)


### Bug Fixes

* Align targets functions with config ([4f4c900](https://github.com/hypersec-io/dfe-engine/commit/4f4c9008e9819f8151f0cd7bea246143cd7083bd))

## [1.3.28](https://github.com/hypersec-io/dfe-engine/compare/v1.3.27...v1.3.28) (2026-01-24)


### Bug Fixes

* Missing custom_message in new exception ([e79d057](https://github.com/hypersec-io/dfe-engine/commit/e79d0574073edb3a277fedb84cca57044e44386b))

## [1.3.27](https://github.com/hypersec-io/dfe-engine/compare/v1.3.26...v1.3.27) (2026-01-24)


### Bug Fixes

* New custom exception for no updates to a config ([8b41add](https://github.com/hypersec-io/dfe-engine/commit/8b41add31bd3c2ecc09b2aa7ab79b858cb937699))

## [1.3.26](https://github.com/hypersec-io/dfe-engine/compare/v1.3.25...v1.3.26) (2026-01-24)


### Bug Fixes

* config_get returning dict ([201a1ed](https://github.com/hypersec-io/dfe-engine/commit/201a1ede16345fbfdce050f5000fe4c5ac8d74e3))

## [1.3.25](https://github.com/hypersec-io/dfe-engine/compare/v1.3.24...v1.3.25) (2026-01-24)


### Bug Fixes

* Immutable dict causing issues ([696911b](https://github.com/hypersec-io/dfe-engine/commit/696911bf74180ff648407236df65736a78467ec1))

## [1.3.24](https://github.com/hypersec-io/dfe-engine/compare/v1.3.23...v1.3.24) (2026-01-24)


### Bug Fixes

* New exception for config ([bc0d713](https://github.com/hypersec-io/dfe-engine/commit/bc0d7133ce6de275cc94e268bc45f4ea25b0f5b4))

## [1.3.23](https://github.com/hypersec-io/dfe-engine/compare/v1.3.22...v1.3.23) (2026-01-24)


### Bug Fixes

* New config has key function ([e45fad0](https://github.com/hypersec-io/dfe-engine/commit/e45fad0824ddd04115448b6cb51e1bab039a1556))

## [1.3.22](https://github.com/hypersec-io/dfe-engine/compare/v1.3.21...v1.3.22) (2026-01-24)


### Bug Fixes

* Add ability to write to a key in config update ([cffd615](https://github.com/hypersec-io/dfe-engine/commit/cffd6159678f75c8a0cf82f4374c9c5132807e3a))

## [1.3.21](https://github.com/hypersec-io/dfe-engine/compare/v1.3.20...v1.3.21) (2026-01-22)


### Bug Fixes

* Added test for config as well as minor patches for targets ([72d74f1](https://github.com/hypersec-io/dfe-engine/commit/72d74f1eac62c56c50dee1fdbe814d08a0647746))

## [1.3.20](https://github.com/hypersec-io/dfe-engine/compare/v1.3.19...v1.3.20) (2026-01-22)


### Bug Fixes

* Move to only allow path spec ([ac5ff68](https://github.com/hypersec-io/dfe-engine/commit/ac5ff68286a7f4a38aa29d977c68c8e72f5da607))

## [1.3.19](https://github.com/hypersec-io/dfe-engine/compare/v1.3.18...v1.3.19) (2026-01-21)


### Bug Fixes

* Including subdir in Config object ([91cefea](https://github.com/hypersec-io/dfe-engine/commit/91cefea1905102a246aff9ce6b860f74264de68a))

## [1.3.18](https://github.com/hypersec-io/dfe-engine/compare/v1.3.17...v1.3.18) (2026-01-21)


### Bug Fixes

* Use config_subdir_name to string together config dir ([7b1944f](https://github.com/hypersec-io/dfe-engine/commit/7b1944f8c5eb2f404f7b0c8ac9a3a2173449f417))

## [1.3.17](https://github.com/hypersec-io/dfe-engine/compare/v1.3.16...v1.3.17) (2026-01-21)


### Bug Fixes

* Move to just raise config keyerror ([68b2031](https://github.com/hypersec-io/dfe-engine/commit/68b2031ff6cf4f9ee2eb2eba757775e6a093c137))

## [1.3.16](https://github.com/hypersec-io/dfe-engine/compare/v1.3.15...v1.3.16) (2026-01-21)


### Bug Fixes

* Preventing config from creating config directory ([897c2de](https://github.com/hypersec-io/dfe-engine/commit/897c2dee7a7f8b53f7abcaf887dc02341de7595b))

## [1.3.15](https://github.com/hypersec-io/dfe-engine/compare/v1.3.14...v1.3.15) (2026-01-21)


### Bug Fixes

* Adding config key extract ([8f7f210](https://github.com/hypersec-io/dfe-engine/commit/8f7f210338ff0c4e0634a4b46b0efd395ce95f9f))

## [1.3.14](https://github.com/hypersec-io/dfe-engine/compare/v1.3.13...v1.3.14) (2026-01-20)


### Bug Fixes

* Deprecating older code and updates to include new config module ([0667a41](https://github.com/hypersec-io/dfe-engine/commit/0667a4137fbfe436eb1435c2a946362e4c9385fb))

## [1.3.13](https://github.com/hypersec-io/dfe-engine/compare/v1.3.12...v1.3.13) (2026-01-20)


### Bug Fixes

* New concept of target warning that is not detrimental to execution ([a431181](https://github.com/hypersec-io/dfe-engine/commit/a43118125145146692574f029a189b5700a17805))

## [1.3.12](https://github.com/hypersec-io/dfe-engine/compare/v1.3.11...v1.3.12) (2026-01-20)


### Bug Fixes

* New error for target not needing an update ([8986ea6](https://github.com/hypersec-io/dfe-engine/commit/8986ea6f35bdaeb512384f17c21a1531012595b6))

## [1.3.11](https://github.com/hypersec-io/dfe-engine/compare/v1.3.10...v1.3.11) (2026-01-20)


### Bug Fixes

* New exception for target keys ([43d56c8](https://github.com/hypersec-io/dfe-engine/commit/43d56c8c8dfb906267761cfa388138361456bb38))

## [1.3.10](https://github.com/hypersec-io/dfe-engine/compare/v1.3.9...v1.3.10) (2026-01-20)


### Bug Fixes

* Allow custom messages in targets errors ([0b385ad](https://github.com/hypersec-io/dfe-engine/commit/0b385ad13da07bdcebc274d55dce2153b03c9a58))

## [1.3.9](https://github.com/hypersec-io/dfe-engine/compare/v1.3.8...v1.3.9) (2026-01-20)


### Bug Fixes

* New target get data function ([c2b2651](https://github.com/hypersec-io/dfe-engine/commit/c2b2651243efaca44958d287ab3e60f199d23cec))

## [1.3.8](https://github.com/hypersec-io/dfe-engine/compare/v1.3.7...v1.3.8) (2026-01-20)


### Bug Fixes

* New exception ([ec04f8b](https://github.com/hypersec-io/dfe-engine/commit/ec04f8b1fca595597d07186d30055b35d97e71a8))

## [1.3.7](https://github.com/hypersec-io/dfe-engine/compare/v1.3.6...v1.3.7) (2026-01-20)


### Bug Fixes

* Updates to targets exceptions ([ff2ef83](https://github.com/hypersec-io/dfe-engine/commit/ff2ef831b6d1a65b3b5eb2ce4f6ec808745bda24))

## [1.3.6](https://github.com/hypersec-io/dfe-engine/compare/v1.3.5...v1.3.6) (2026-01-19)


### Bug Fixes

* Update uv lock ([63e2035](https://github.com/hypersec-io/dfe-engine/commit/63e2035d131cf189f78bc1e4764f898c11b88cac))

## [1.3.5](https://github.com/hypersec-io/dfe-engine/compare/v1.3.4...v1.3.5) (2026-01-19)


### Bug Fixes

* Update engine to use pylib 2.14.6 ([4a351e7](https://github.com/hypersec-io/dfe-engine/commit/4a351e71211087f6d6c89e96224368c28a1190f0))

## [1.3.4](https://github.com/hypersec-io/dfe-engine/compare/v1.3.3...v1.3.4) (2026-01-19)


### Bug Fixes

* Uses hs-pylib 2.14.5 ([0a7f491](https://github.com/hypersec-io/dfe-engine/commit/0a7f4916da71cb135970fe21d477b080b1ad6eed))

## [1.3.3](https://github.com/hypersec-io/dfe-engine/compare/v1.3.2...v1.3.3) (2026-01-19)


### Bug Fixes

* Using hs-pyblib 2.14.3 ([ec1d74e](https://github.com/hypersec-io/dfe-engine/commit/ec1d74ea5345c611f00b51114913e246d36daa00))

# [1.3.0](https://github.com/hypersec-io/dfe-engine/compare/v1.2.0...v1.3.0) (2026-01-16)


### Features

* add pagination, storage adapters, and documentation diagrams ([879ce4b](https://github.com/hypersec-io/dfe-engine/commit/879ce4b53815ee2cd3c2592d07adfbd88a19a5c4))

# [1.2.0](https://github.com/hypersec-io/dfe-engine/compare/v1.1.3...v1.2.0) (2026-01-16)


### Features

* add unified Query API with Arrow IPC wire format ([2a6e9de](https://github.com/hypersec-io/dfe-engine/commit/2a6e9de8d2ee32e83d63fadb95b3a06e98bb654a))

## [1.1.3](https://github.com/hypersec-io/dfe-engine/compare/v1.1.2...v1.1.3) (2025-12-16)


### Bug Fixes

* update ci submodules with auto-update config ([1ae4cc6](https://github.com/hypersec-io/dfe-engine/commit/1ae4cc6c12bd3555ddb4e2009e24dacac7753755))

## [1.1.2](https://github.com/hypersec-io/dfe-engine/compare/v1.1.1...v1.1.2) (2025-12-08)


### Bug Fixes

* refactor complex functions and remove code TODOs ([31c1773](https://github.com/hypersec-io/dfe-engine/commit/31c1773d770d941ee409b852e2d988b322f5a3d7))

## [1.1.1](https://github.com/hypersec-io/dfe-engine/compare/v1.1.0...v1.1.1) (2025-12-08)


### Bug Fixes

* move ClickHouse integration tests to tests/integration ([7e6f28b](https://github.com/hypersec-io/dfe-engine/commit/7e6f28b6a4cea1db7a1985ec60af0e851b7f82fb))

# [1.1.0](https://github.com/hypersec-io/dfe-engine/compare/v1.0.0...v1.1.0) (2025-12-08)


### Bug Fixes

* resolve CI test failures and linting issues ([dbec295](https://github.com/hypersec-io/dfe-engine/commit/dbec295990bcd21a3622875a2c23e6e7634252d7))


### Features

* remove legacy dfe_logger and logger passthrough patterns ([e4e6137](https://github.com/hypersec-io/dfe-engine/commit/e4e6137617a3c45be2b94eed5bd40f6f280e0672))

# 1.0.0 (2025-12-05)


### Features

* initial dfe-engine structure with modules from dfe-cli-core ([5431956](https://github.com/hypersec-io/dfe-engine/commit/543195637f99eb2b24f2b9f65d76eb72b8d9f17b))
