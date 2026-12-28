"""os#2 Group B1 proofs: omctl help tables and capability catalogue render from settings."""
import support

import copy
import hashlib
import json
import pathlib
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

import om_settings as settings
from omctl import cli, live, registry

# Per-output SHA-256 prefixes (16 hex chars) computed on OLD ed072fd0 with live.values=[] and fallback_values().
ED072FD0_HELP_DIGESTS = {
    'group:dev:agents': '5259746cbbbe812d',
    'group:dev:auth': '056f88e0c4caaab8',
    'group:dev:evidence': 'a9782b0e386a08ac',
    'group:dev:host': '4fc5b8cd6245bf2f',
    'group:dev:link': 'd815b1041974e3d9',
    'group:dev:net': '956fedf00c5baad6',
    'group:dev:preview': '18f7ef10fc285ed9',
    'group:dev:projects': '9cb280a90ccaf216',
    'group:dev:secrets': '0c2662066da92d3b',
    'group:dev:tasks': '3b87b5e2179ca296',
    'json-group:dev:agents': '355313ebdd8b9d56',
    'json-group:dev:auth': '3267971f3ae368aa',
    'json-group:dev:evidence': 'e4f50c74fd55eecc',
    'json-group:dev:host': 'c5bfbf1839811bae',
    'json-group:dev:link': '048fe5b30ef36bcc',
    'json-group:dev:net': '5ddc12e76143cd71',
    'json-group:dev:preview': '4f1df6573e4ad7b7',
    'json-group:dev:projects': '91b028e21b7f085a',
    'json-group:dev:secrets': '0881b96fd76d3572',
    'json-group:dev:tasks': '7e4253296b1a812e',
    'json-leaf:dev:agents list': 'd435624f1377d2e2',
    'json-leaf:dev:agents run': 'bfbe321b1ce90e80',
    'json-leaf:dev:agents sessions': 'c9d611a66970dc28',
    'json-leaf:dev:agents status': 'bee4de2f980b9309',
    'json-leaf:dev:agents stop': 'e4a0ddc9dad87b47',
    'json-leaf:dev:agents test': '651573b35642f738',
    'json-leaf:dev:auth check': '4c8628626eecbe77',
    'json-leaf:dev:auth heal': '3c8f995411819b2f',
    'json-leaf:dev:auth login': 'b8d79d52fc9d1236',
    'json-leaf:dev:auth status': '5d76d96146bfe413',
    'json-leaf:dev:evidence list': '7f5053923229f1ad',
    'json-leaf:dev:evidence view': 'b287e6bc1d3e9b89',
    'json-leaf:dev:host admin': '4403c41cba4e0ff4',
    'json-leaf:dev:host browser': 'd4d0705d419f707f',
    'json-leaf:dev:host check': '316b2136df588291',
    'json-leaf:dev:host context': '7f448b5347ed5d77',
    'json-leaf:dev:host db': '980c77927aa20e11',
    'json-leaf:dev:host disk': '22d8c0a29ff1591a',
    'json-leaf:dev:host hermes': 'bab8ccdb969152b6',
    'json-leaf:dev:host limits': '51154a2312140000',
    'json-leaf:dev:host orca': 'e26ca081ad89e459',
    'json-leaf:dev:host rebuild': 'd76290068bf49b56',
    'json-leaf:dev:host update accept': 'c67023bbfe19557f',
    'json-leaf:dev:host update accept plan': 'b652001a33497766',
    'json-leaf:dev:host update apply': '7f2381c31c0594b5',
    'json-leaf:dev:host update integrity': 'a13c759ff3d3a548',
    'json-leaf:dev:host update pins': 'df00abdd3c8749c8',
    'json-leaf:dev:host update plan': '61a19ed0b4e2b088',
    'json-leaf:dev:host update status': '6bcf477d3d95234e',
    'json-leaf:dev:link access': '21a698551cc9fc89',
    'json-leaf:dev:link dns': '7c123765c10bc9cd',
    'json-leaf:dev:link preflight': 'ee21b732bc957bf2',
    'json-leaf:dev:link status': '1fd2d8ec73f850b8',
    'json-leaf:dev:net status': 'ffa6930e296ec405',
    'json-leaf:dev:preview apply': '10a4c6831fa073b0',
    'json-leaf:dev:preview down': '523c9cabde388376',
    'json-leaf:dev:preview list': '294dab98989b6654',
    'json-leaf:dev:preview local': 'de52ee8818c07c70',
    'json-leaf:dev:preview plan': '87f7b130dacf461b',
    'json-leaf:dev:projects add': '8ba064c3b2085361',
    'json-leaf:dev:projects check': '634f52c6df6437db',
    'json-leaf:dev:projects clone': '6f8976302fa0cecf',
    'json-leaf:dev:projects create': '585a94cfb81e1f3d',
    'json-leaf:dev:projects list': '748f6ae64c8a6c5a',
    'json-leaf:dev:projects migrate': 'c191f90280f65a2d',
    'json-leaf:dev:projects orca-default': '98bd067bee3689d9',
    'json-leaf:dev:projects rename': 'c0abb82e80698d7f',
    'json-leaf:dev:projects unregister': 'ee11e1bda330c09e',
    'json-leaf:dev:secrets account': 'ed66ce724f0ebbeb',
    'json-leaf:dev:secrets adopt': 'f64e82f830435bd5',
    'json-leaf:dev:secrets audit': '5e733999b9affdcd',
    'json-leaf:dev:secrets backup': '86782a5f0c2a7cb7',
    'json-leaf:dev:secrets cert': 'd05e3d83b5b52100',
    'json-leaf:dev:secrets configure': '8ede19826d9f62e9',
    'json-leaf:dev:secrets create': 'bd371424fa5a6ef8',
    'json-leaf:dev:secrets default': 'e3d7f826bdc00b24',
    'json-leaf:dev:secrets delete': '5923330146f5704b',
    'json-leaf:dev:secrets domain': 'ea05594bbf70a893',
    'json-leaf:dev:secrets get': '14f98e9580ea534e',
    'json-leaf:dev:secrets import': '871bc5d1af6bf903',
    'json-leaf:dev:secrets info': 'e19dd9f5052199bf',
    'json-leaf:dev:secrets list': 'edb4d83ec5054957',
    'json-leaf:dev:secrets note': 'fb761c6f37eee043',
    'json-leaf:dev:secrets password': '3be8a53f1ea7b8f2',
    'json-leaf:dev:secrets password-manager': 'c1084f9706ec8ac3',
    'json-leaf:dev:secrets proposal': '81095c2764ca6d4f',
    'json-leaf:dev:secrets purge': '010a6d9c12a48385',
    'json-leaf:dev:secrets recover': '44f3413942cbfbf2',
    'json-leaf:dev:secrets remove': '811805ea2743fa97',
    'json-leaf:dev:secrets removed': 'a73d65c9f85f746b',
    'json-leaf:dev:secrets restore': '185a96ce26ba0bae',
    'json-leaf:dev:secrets run': '1da904d0545ee613',
    'json-leaf:dev:secrets search': 'b75df3eee66489d6',
    'json-leaf:dev:secrets set': 'cef75fc0aa87f768',
    'json-leaf:dev:secrets show': '788d50faa45e0f81',
    'json-leaf:dev:secrets status': 'd9d9ca5b2653433f',
    'json-leaf:dev:secrets sync': '1eca210e555e48aa',
    'json-leaf:dev:secrets tree': 'fb3b4af1c480cc8a',
    'json-leaf:dev:tasks acknowledge-request': '75686592a09e1a3c',
    'json-leaf:dev:tasks add': 'a2ac4e84b99863cd',
    'json-leaf:dev:tasks afk': 'ad88f97e13cba30d',
    'json-leaf:dev:tasks ask': 'd3367c873ca1bf29',
    'json-leaf:dev:tasks board build': 'a93c1c94c0a0a603',
    'json-leaf:dev:tasks board step add': '3fb4cd2175a4f209',
    'json-leaf:dev:tasks board step done': '5b809c0db77b1b77',
    'json-leaf:dev:tasks board step drop': '8331ab96acb3ea71',
    'json-leaf:dev:tasks board step list': '7979d571712e6bba',
    'json-leaf:dev:tasks coordinators resume-all': '5d0f154684e452f0',
    'json-leaf:dev:tasks list': '1cf67e48a233a6e8',
    'json-leaf:dev:tasks needs-you': 'acd3261ebd5bd358',
    'json-leaf:dev:tasks operation capabilities': '4b79520f347c2297',
    'json-leaf:dev:tasks operation request': '72a851901f187646',
    'json-leaf:dev:tasks operation show': '68d30d569ec1455b',
    'json-leaf:dev:tasks remove': '193a90529b818bcb',
    'json-leaf:dev:tasks reply': '283d57594e0a0faf',
    'json-leaf:dev:tasks resolve-request': '018a24ffc7806c96',
    'json-leaf:dev:tasks result': '54f9ba7fceacb821',
    'json-leaf:dev:tasks resume-stopped': '057623929937cb8b',
    'json-leaf:dev:tasks retire-request': 'c9b6174ee995d3e8',
    'json-leaf:dev:tasks roles director': '1151280a896c638b',
    'json-leaf:dev:tasks roles lead': 'dc1ea240c17ba8ea',
    'json-leaf:dev:tasks roles report': '170fe637ff85b196',
    'json-leaf:dev:tasks roles temporary': '646c25b5ddf3e073',
    'json-leaf:dev:tasks show-request': '678dbadf582c0911',
    'json-leaf:dev:tasks start-ready': '35efe0664a528138',
    'json-leaf:dev:tasks status': '6c81fe7cec954245',
    'json-leaf:dev:tasks wake': '0f4a2fcdf858e9ae',
    'json-top:dev': '607810b6791c91a7',
    'leaf-short:dev:agents list': '0f2b8dfb65c6e77a',
    'leaf-short:dev:agents run': '21c2a6e124d135ec',
    'leaf-short:dev:agents sessions': 'd80e461701f740ca',
    'leaf-short:dev:agents status': 'cdc58ea59e3f88a3',
    'leaf-short:dev:agents stop': '89e989f1c5f48f63',
    'leaf-short:dev:agents test': 'c30945b09ef4de30',
    'leaf-short:dev:auth check': '66bcbfa90066dfc6',
    'leaf-short:dev:auth heal': '939ac24c559736d0',
    'leaf-short:dev:auth login': '8d86e394009d169a',
    'leaf-short:dev:auth status': '8637629d8e625cb3',
    'leaf-short:dev:evidence list': '75cf63df7a637efa',
    'leaf-short:dev:evidence view': '9843e95eeb988a34',
    'leaf-short:dev:host admin': '3b13e9b3e2c0c88c',
    'leaf-short:dev:host browser': 'da67e088bab7dc2b',
    'leaf-short:dev:host check': '500e848bf1863d1e',
    'leaf-short:dev:host context': '459f9f0975996f99',
    'leaf-short:dev:host db': 'e68dad1b36f561a5',
    'leaf-short:dev:host disk': 'a853150174db9256',
    'leaf-short:dev:host hermes': '38f361faa728e7eb',
    'leaf-short:dev:host limits': 'b94d6c4f71f272a8',
    'leaf-short:dev:host orca': '83e49457417ae7e1',
    'leaf-short:dev:host rebuild': 'af24d747a558d527',
    'leaf-short:dev:host update accept': '48eebe7b893c9b4d',
    'leaf-short:dev:host update accept plan': '8e31d6157a130d20',
    'leaf-short:dev:host update apply': '0836438fe5550805',
    'leaf-short:dev:host update integrity': '51a420e2210b54a5',
    'leaf-short:dev:host update pins': 'be5618485dcfecfe',
    'leaf-short:dev:host update plan': '9abe9fd934790872',
    'leaf-short:dev:host update status': '2a60a2555db64edb',
    'leaf-short:dev:link access': 'e79acd910e858d11',
    'leaf-short:dev:link dns': '2c100acee6d5c79e',
    'leaf-short:dev:link preflight': 'c437f7da419b5a44',
    'leaf-short:dev:link status': '66d05711ef8548c6',
    'leaf-short:dev:net status': '5900bc27aa3f9248',
    'leaf-short:dev:preview apply': '75cd59c50f285130',
    'leaf-short:dev:preview down': 'c11fb7b2b5e771c9',
    'leaf-short:dev:preview list': '6bc60d202412628f',
    'leaf-short:dev:preview local': '40348e5d4b567800',
    'leaf-short:dev:preview plan': 'b4f98aed3cdb5d81',
    'leaf-short:dev:projects add': '911f6ae964547e6a',
    'leaf-short:dev:projects check': '04c854f784bda2c7',
    'leaf-short:dev:projects clone': '19e0c11dc1265cbd',
    'leaf-short:dev:projects create': '57e694a410c762f2',
    'leaf-short:dev:projects list': 'f1b0d14b7de12aec',
    'leaf-short:dev:projects migrate': '9ec1146bf797519f',
    'leaf-short:dev:projects orca-default': '66ba108ba22767e3',
    'leaf-short:dev:projects rename': '7c18c72257929c95',
    'leaf-short:dev:projects unregister': '0eaad028ae5dd22e',
    'leaf-short:dev:secrets account': '297a3ebde7e7e36b',
    'leaf-short:dev:secrets adopt': 'f5bf3a102e958e75',
    'leaf-short:dev:secrets audit': '185759394fecd609',
    'leaf-short:dev:secrets backup': 'eaa96131003ff5f8',
    'leaf-short:dev:secrets cert': 'ec9492eb732a8cc4',
    'leaf-short:dev:secrets configure': '421ae09b96ebaa7f',
    'leaf-short:dev:secrets create': '539a379f54b3b77a',
    'leaf-short:dev:secrets default': 'a483b67b98b4ebb7',
    'leaf-short:dev:secrets delete': 'dfd6257dfea67a7d',
    'leaf-short:dev:secrets domain': '738985de27a7a821',
    'leaf-short:dev:secrets get': '637b1bb33bff4cc5',
    'leaf-short:dev:secrets import': 'e4540f4a2b7f8570',
    'leaf-short:dev:secrets info': '2adc0a7208bcdaec',
    'leaf-short:dev:secrets list': '829b98713279bd7f',
    'leaf-short:dev:secrets note': 'a3324447caf029c1',
    'leaf-short:dev:secrets password': 'c81cab972c2e7fb8',
    'leaf-short:dev:secrets password-manager': 'b5e15b8511b4731b',
    'leaf-short:dev:secrets proposal': '38a38b20d1810943',
    'leaf-short:dev:secrets purge': '04bdaed1307a50f7',
    'leaf-short:dev:secrets recover': '2d4fc595f669fac1',
    'leaf-short:dev:secrets remove': 'd7e41113fde2ab43',
    'leaf-short:dev:secrets removed': 'b444a38116973003',
    'leaf-short:dev:secrets restore': '9a9b7d9e364e4692',
    'leaf-short:dev:secrets run': '349bb2724ddeff7f',
    'leaf-short:dev:secrets search': '50c7aac32b30a407',
    'leaf-short:dev:secrets set': '59202522fd2aeb67',
    'leaf-short:dev:secrets show': '5d095b234c7e2048',
    'leaf-short:dev:secrets status': 'c7a26c3a49c86a49',
    'leaf-short:dev:secrets sync': 'e90c082183dcd83c',
    'leaf-short:dev:secrets tree': '846cc77e8d4ed52a',
    'leaf-short:dev:tasks acknowledge-request': 'abad0c5cb93aa91b',
    'leaf-short:dev:tasks add': '44374c611bdb53f0',
    'leaf-short:dev:tasks afk': '1a8b2423862143ce',
    'leaf-short:dev:tasks ask': '8fe5c8f8a4128b95',
    'leaf-short:dev:tasks board build': '3c5a8372cb877f5a',
    'leaf-short:dev:tasks board step add': 'cb7a2d0265556223',
    'leaf-short:dev:tasks board step done': '9063d36492361f4b',
    'leaf-short:dev:tasks board step drop': 'ffdd459205c92700',
    'leaf-short:dev:tasks board step list': '169f80bc17ea7b87',
    'leaf-short:dev:tasks coordinators resume-all': 'ecb00a796d3edd0c',
    'leaf-short:dev:tasks list': 'fbb963e2a60ceb9d',
    'leaf-short:dev:tasks needs-you': 'f9aba6f66fca6c5b',
    'leaf-short:dev:tasks operation capabilities': 'fb1b70c703232621',
    'leaf-short:dev:tasks operation request': '39ff9cc4d3fcc40b',
    'leaf-short:dev:tasks operation show': 'c87d0e7d16ff5076',
    'leaf-short:dev:tasks remove': '203816a4998371cb',
    'leaf-short:dev:tasks reply': 'ae3788b6331c24cd',
    'leaf-short:dev:tasks resolve-request': '7e4f151f9857ca3b',
    'leaf-short:dev:tasks result': '2742fe911c3c1ac3',
    'leaf-short:dev:tasks resume-stopped': '27a1742c6441dece',
    'leaf-short:dev:tasks retire-request': '024203a5f4fd9962',
    'leaf-short:dev:tasks roles director': '09f3c5c5a6a5a008',
    'leaf-short:dev:tasks roles lead': '7bcbd3f291c72cd6',
    'leaf-short:dev:tasks roles report': '74dd8431396fae98',
    'leaf-short:dev:tasks roles temporary': '208d40a6d36bef41',
    'leaf-short:dev:tasks show-request': '95a1697da48ca3dc',
    'leaf-short:dev:tasks start-ready': 'afb2add5855932aa',
    'leaf-short:dev:tasks status': 'fe898a80d0634f5c',
    'leaf-short:dev:tasks wake': '010b377deb6c288e',
    'leaf:dev:agents list': '7418b879b8b0b580',
    'leaf:dev:agents run': '8bbbb6e650119e6c',
    'leaf:dev:agents sessions': '9ff74ddc1c1d9f70',
    'leaf:dev:agents status': '852f9a22ea4a3df0',
    'leaf:dev:agents stop': 'd58eef80eb26c502',
    'leaf:dev:agents test': '7eb61166d4eb8b68',
    'leaf:dev:auth check': 'a64bbcd15df817a1',
    'leaf:dev:auth heal': 'f0bce577feaa7618',
    'leaf:dev:auth login': '03192873cab89186',
    'leaf:dev:auth status': 'a0c0b71d6219f507',
    'leaf:dev:evidence list': '755fcfa43a5e24b1',
    'leaf:dev:evidence view': '58bf84c9ae75176b',
    'leaf:dev:host admin': 'e10aa84ef561d7fe',
    'leaf:dev:host browser': '1401b88379a0058f',
    'leaf:dev:host check': 'a32c4af19fa8f132',
    'leaf:dev:host context': '0ca3693416acdfb7',
    'leaf:dev:host db': '09b5315182452fbb',
    'leaf:dev:host disk': '7a6937cf3eea74f1',
    'leaf:dev:host hermes': 'c1763121d6967128',
    'leaf:dev:host limits': 'e9ec2b4e0fdea444',
    'leaf:dev:host orca': '80ee8f88b43244ae',
    'leaf:dev:host rebuild': 'd179bed49e9a883c',
    'leaf:dev:host update accept': '93a7c75578036971',
    'leaf:dev:host update accept plan': '2bd35f48eb6a3067',
    'leaf:dev:host update apply': 'b736a71ae930bd83',
    'leaf:dev:host update integrity': '9c77329295ac1eb9',
    'leaf:dev:host update pins': 'ffcb32169cea150d',
    'leaf:dev:host update plan': '9b895544d0b95970',
    'leaf:dev:host update status': 'a41109ae17fb9a3d',
    'leaf:dev:link access': '0e1b666e83a57f7f',
    'leaf:dev:link dns': '71eb78111616a6a2',
    'leaf:dev:link preflight': '22b3fb4e3088090f',
    'leaf:dev:link status': 'b040aca710a81a28',
    'leaf:dev:net status': '4e7a807e9db295e0',
    'leaf:dev:preview apply': '0e4fe7a3058fee08',
    'leaf:dev:preview down': '18c7bf89f1ea28b8',
    'leaf:dev:preview list': '98a4fa20c4ed9e19',
    'leaf:dev:preview local': '69b88e4bc5fe7d22',
    'leaf:dev:preview plan': '1590951cd895857f',
    'leaf:dev:projects add': 'd9a3f7f8ee2b97fd',
    'leaf:dev:projects check': 'bb722f57d44f31a5',
    'leaf:dev:projects clone': 'b655132fc2b4255f',
    'leaf:dev:projects create': 'bceb9dc45700ab17',
    'leaf:dev:projects list': '9e63c0598ea3595e',
    'leaf:dev:projects migrate': 'b491647732623dc8',
    'leaf:dev:projects orca-default': 'bbbd0db94901812c',
    'leaf:dev:projects rename': 'afdcd552f8de67b1',
    'leaf:dev:projects unregister': '15b6fa347220fe16',
    'leaf:dev:secrets account': '8da33d70ff44d0d2',
    'leaf:dev:secrets adopt': '6abd0b53d0e24499',
    'leaf:dev:secrets audit': 'eca9c8fbc0022b01',
    'leaf:dev:secrets backup': 'c394405b38fb1cd2',
    'leaf:dev:secrets cert': 'de5c87d021aa5e42',
    'leaf:dev:secrets configure': 'a31a01f76f2eda40',
    'leaf:dev:secrets create': '9bf79388460ea92d',
    'leaf:dev:secrets default': 'de6289a4cfd54f7f',
    'leaf:dev:secrets delete': '55c813dd17c03dbe',
    'leaf:dev:secrets domain': '27bc0127768e80df',
    'leaf:dev:secrets get': 'de21ad81fe085206',
    'leaf:dev:secrets import': 'c5c9de359372f63b',
    'leaf:dev:secrets info': '4f9cf2d80e0ac7e0',
    'leaf:dev:secrets list': 'a7bf8a21c663f213',
    'leaf:dev:secrets note': '90d7ce5567446ec1',
    'leaf:dev:secrets password': 'a2eb6a562ac60726',
    'leaf:dev:secrets password-manager': 'a2945c6d18a27e04',
    'leaf:dev:secrets proposal': '2f5aee880adf080c',
    'leaf:dev:secrets purge': 'ccefabc39e17255e',
    'leaf:dev:secrets recover': '708d18e87998a476',
    'leaf:dev:secrets remove': 'ea68f0c0ea3a50c1',
    'leaf:dev:secrets removed': '37543d23f1e91a79',
    'leaf:dev:secrets restore': '0e9ba68f8193a689',
    'leaf:dev:secrets run': '6999d786c7d3ca61',
    'leaf:dev:secrets search': 'ede2a84470acdefc',
    'leaf:dev:secrets set': 'aa9de7738f335148',
    'leaf:dev:secrets show': '98b9171fb889d375',
    'leaf:dev:secrets status': '4cc7012a654ad30f',
    'leaf:dev:secrets sync': '4b06dbfe5182f748',
    'leaf:dev:secrets tree': '1392d6e29a959701',
    'leaf:dev:tasks acknowledge-request': '41a02964b3291d85',
    'leaf:dev:tasks add': '64d1333a49bea549',
    'leaf:dev:tasks afk': 'b02480f7dee7d4f2',
    'leaf:dev:tasks ask': '57277ba3f50cec55',
    'leaf:dev:tasks board build': 'ddcf9f83367cf2ab',
    'leaf:dev:tasks board step add': '392a3ad47168a181',
    'leaf:dev:tasks board step done': '6c7a6578354803ea',
    'leaf:dev:tasks board step drop': 'd0c27d4b1c338582',
    'leaf:dev:tasks board step list': '4567fec18dc8aa93',
    'leaf:dev:tasks coordinators resume-all': '6fdf1489cde103fd',
    'leaf:dev:tasks list': '93842857d90e3428',
    'leaf:dev:tasks needs-you': 'be914a6bf736eb04',
    'leaf:dev:tasks operation capabilities': 'c78f95708f808f1b',
    'leaf:dev:tasks operation request': '63e845d9b7ea0fa7',
    'leaf:dev:tasks operation show': '5a4f708c538aede6',
    'leaf:dev:tasks remove': '628a9ee8fc8aed8e',
    'leaf:dev:tasks reply': '644cdc177c21be9f',
    'leaf:dev:tasks resolve-request': '97488a5a60f58ba0',
    'leaf:dev:tasks result': '98be0d9519ea41b1',
    'leaf:dev:tasks resume-stopped': '54521f6911e25ca5',
    'leaf:dev:tasks retire-request': '33098cdab8c63dcf',
    'leaf:dev:tasks roles director': 'dc41b29a02de1e83',
    'leaf:dev:tasks roles lead': '0991fd889a105cc9',
    'leaf:dev:tasks roles report': '229ecdb058ec11f7',
    'leaf:dev:tasks roles temporary': '851630cc7ed8cb5b',
    'leaf:dev:tasks show-request': 'b243b5d72f92bbab',
    'leaf:dev:tasks start-ready': 'bf75b321172f9dd4',
    'leaf:dev:tasks status': '2fd27c43ae0920e1',
    'leaf:dev:tasks wake': '23a3296fe7f2c26c',
    'top-short:dev': '767f0f34580c9514',
    'top:dev': '8dd16564cf7294ec',
}
ED072FD0_CAPS_DIGESTS = {
    'admin.capabilities': '4a15ecbbe2125dc4',
    'admin.op.cancel': '62aeb1a9822b76e6',
    'admin.ops': 'f48d1b2744b44b8a',
    'admin.resolve': 'e9b9176e021722c0',
    'admin.resume': '33a362768f251c60',
    'admin.stop': '5ce0294dc7a85b80',
    'ce.evidence': 'e29f0f33fbc20ef8',
    'ce.host_check': '7a9df305c9d4cb79',
    'ce.net': '6e9a99aa6c9f00a0',
    'ce.orca': '76b72ec9a48406d6',
    'ce.previews': 'c72a7d6e0814e4b6',
    'ce.projects': 'a8ded04b97334034',
    'ce.tasks': 'c088906850076b04',
    'ce.update_status': '94dea689a4c2c323',
    'dev.config.replace': '1e09123db8eb90ac',
    'dev.hermes.configure': '579c4355ed075e33',
    'dev.hermes.restart': '1ea851f156130414',
    'dev.host.check': '88c1927b49868690',
    'dev.journal': '33bfa20189ab14ca',
    'dev.orca.maintain': 'd7cdcb5623ec84f3',
    'dev.orca.status': 'df9367833b541dbe',
    'dev.pins.publish': '12778eace0b9f521',
    'dev.preview.down': '5ef3366fb92232b4',
    'dev.reboot': '8b2ed4b7bd981938',
    'dev.release.install': 'a2dd63a7c1ae2315',
    'dev.release.plan': '2524784b7cdf1772',
    'dev.roles.park': '4de1452750993209',
    'dev.roles.park_idle': '8df770b6753dfa63',
    'dev.roles.reconcile': '279e8f4fd8790c08',
    'dev.roles.reestablish': 'de37b4343091e83f',
    'dev.roles.resume': '019fbcf959a92c2e',
    'dev.roles.retire': 'e82f4d6b0bc518a5',
    'dev.roles.start': 'eb4db6542619df94',
    'dev.roles.status': 'f2ef8a006eb08292',
    'dev.roles.switch': 'c6d03db36b508760',
    'dev.system.maintain': '0f2e482259fb9728',
    'dev.unit.start': '5d6a13dbf3905d20',
    'edge.health': '3c4ba8e81c73b8a7',
    'edge.preview.list': '140595b737416023',
    'edge.preview.remove': 'b854770fd71be3b1',
    'git.push': 'e93879a35597c772',
    'github.actions.rerun_failed': '9a79697085ba1fb9',
    'github.attribution': 'd60c3d6f6b456591',
    'github.identity': 'd42cfbbb6605c5b8',
    'github.issue.comment': 'd602c415f5666a3f',
    'github.issue.create': '0d8f068571e2cff8',
    'github.issue.edit': '7e922a190da71bb8',
    'github.labels.delete': '81df83d0cddfefbe',
    'github.main': '828fb351e71fc3e9',
    'github.pr.create': '2d4548e293158568',
    'github.pr.merge': 'd46ff70b25838ac1',
    'github.read': 'c15b261c1d1432f5',
    'owner.exec': '87e0349b080392f8',
    'owner.file.send': '21d1c32acd86e1b4',
    'secrets.delete': '9cab91faa99168d9',
    'secrets.input': '011e723c7a1f9a93',
    'secrets.plan': '64683dd6e006104c',
    'secrets.pm.account.add': 'fe6f672793bd221f',
    'secrets.pm.account.edit': '3bb13db298687157',
    'secrets.pm.account.move': 'de7bd70a36e85d9f',
    'secrets.pm.account.remove': '2bb2bb7c5e0c097c',
    'secrets.pm.audit': '6aa771f1c3f322e6',
    'secrets.pm.cert.list': '43de8758bdaaf3ca',
    'secrets.pm.cert.revoke': 'e6689ab50d8bfdf3',
    'secrets.pm.default.propose': 'c4683a3b0ce9ff35',
    'secrets.pm.entry.add': 'aee94ab7272b2e47',
    'secrets.pm.entry.remove': 'e5dbb78a05d02dcb',
    'secrets.pm.field.remove': '157ffd4f03936935',
    'secrets.pm.import': 'c96eda76ba8074e7',
    'secrets.pm.note': '3e4f98984c9947a9',
    'secrets.pm.password': 'caf137e32c89f48f',
    'secrets.pm.proposal': 'f35749903d90a48e',
    'secrets.pm.removed': '1e1d005ad25e6543',
    'secrets.pm.restore': '6341f559a53adcf7',
    'secrets.pm.search': 'a0a1d203b4ffb8b7',
    'secrets.pm.show': '30d43d949e89aa0b',
    'secrets.pm.sync': '094064ddc409536e',
    'secrets.pm.tree': '317e510472c90459',
    'secrets.pm.value': 'b6ee7305a729cee6',
    'secrets.recovery': '3c3a18ad0bb92f05',
    'secrets.restore': 'ea6d4f39e8533a63',
    'secrets.reveal': '0fb1b0abfddd5886',
    'secrets.tree': 'a9069a285745380f',
    'work.decisions': '2bb5e8098b53905f',
    'work.handover': '345d922a243eaac1',
    'work.how_decided': '9616a3ee455b33d5',
    'work.overview': 'fe8ab941c6e2f495',
}


class GroupB1HelpAndCapabilitiesTests(unittest.TestCase):
    """Proofs for omctl help rendering and om_admin_capabilities descriptions."""

    maxDiff = None

    def test_b1_all_help_texts_and_capabilities_match_ed072fd0_and_follow_second_owner(self):
        groups = sorted({spec.path[0] for spec in registry.REGISTRY})
        default_snap = settings.fallback_values()
        # Host targets and vault choices bind at import. Build the catalogue once
        # under the historical profile, then exercise its live owner substitutions.
        self.enterContext(patch.dict(sys.modules))
        with patch.object(settings, 'core_snapshot', return_value=default_snap):
            for name in ('om_core', 'om_vault_api', 'om_admin_capabilities'):
                sys.modules.pop(name, None)
            import om_admin_capabilities as caps

        alt = dict(
            default_snap,
            owner_name='Alex',
            linux_user='alex',
            github_user='alex-dev',
            home='/srv/alex',
            domain='north.test',
        )

        with patch.object(live, 'values', return_value=[]):
            for label, snap in (('default', default_snap), ('second-owner', alt)):
                with self.subTest(profile=label), patch.object(settings, 'core_snapshot', return_value=snap):
                    outputs = {}
                    for role in registry.ROLES:
                        outputs[f'top:{role}'] = cli.top_help(role)
                        outputs[f'top-short:{role}'] = cli.top_help(role, short=True)
                        outputs[f'json-top:{role}'] = json.dumps(cli.help_data((), None, role), sort_keys=True)
                        for group in groups:
                            outputs[f'group:{role}:{group}'] = cli.group_help((group,), role)
                            outputs[f'json-group:{role}:{group}'] = json.dumps(
                                cli.help_data((group,), None, role), sort_keys=True
                            )
                        for spec in registry.REGISTRY:
                            outputs[f'leaf:{role}:{spec.name}'] = cli.leaf_help(spec, role=role)
                            outputs[f'leaf-short:{role}:{spec.name}'] = cli.leaf_help(spec, short=True, role=role)
                            outputs[f'json-leaf:{role}:{spec.name}'] = json.dumps(
                                cli.help_data(spec.path, spec, role), sort_keys=True
                            )

                    for where, text in outputs.items():
                        for token in registry.HELP_PLACEHOLDERS:
                            self.assertNotIn(token, text, f'leftover {token} in {where}')
                        if label == 'second-owner':
                            self.assertNotIn('j3w1', text, f'j3w1 leaked into {where}')
                            self.assertNotIn('/home/j3w1', text, f'/home/j3w1 leaked into {where}')

                    if label == 'default':
                        got_help = {
                            k: hashlib.sha256(v.encode('utf-8')).hexdigest()[:16] for k, v in outputs.items()
                        }
                        self.assertEqual(got_help, ED072FD0_HELP_DIGESTS)
                    else:
                        joined = '\n'.join(outputs.values())
                        self.assertIn('Runs as alex, never as root.', joined)
                        self.assertIn('Only Alex starts it.', joined)
                        self.assertIn('GitHub account alex-dev', joined)
                        self.assertIn('/srv/alex/worktrees', joined)
                        self.assertIn('alex-dev/os', joined)
                        self.assertIn('omctl tasks add north.test OM-0102', joined)

                        pub_data = json.dumps(
                            cli.help_data(
                                ('projects', 'orca-default'),
                                registry.by_path(('projects', 'orca-default')),
                                registry.DEV,
                                public_defaults=True,
                            )
                        )
                        self.assertIn('/home/alex/worktrees', pub_data)
                        self.assertNotIn('/home/j3w1/worktrees', pub_data)

                        # Public help_data (afk operations, catalog, group) and rendered COMMANDS.md
                        # must keep public defaults and never leak the configured second owner.
                        pub_afk = json.dumps(
                            cli.help_data(
                                ('tasks', 'afk'),
                                registry.by_path(('tasks', 'afk')),
                                registry.DEV,
                                public_defaults=True,
                            )
                        )
                        self.assertNotIn('Alex', pub_afk)
                        self.assertNotIn('j3w1', pub_afk)
                        self.assertIn('until the owner ends it', pub_afk)
                        pub_catalog = json.dumps(cli.help_data((), None, registry.DEV, public_defaults=True))
                        self.assertNotIn('Alex', pub_catalog)
                        pub_group = json.dumps(cli.help_data(('tasks',), None, registry.DEV, public_defaults=True))
                        self.assertNotIn('Alex', pub_group)
                        import importlib.util
                        ref_spec = importlib.util.spec_from_file_location(
                            '_render_command_reference',
                            support.ROOT / 'tools/render-command-reference.py',
                        )
                        ref_mod = importlib.util.module_from_spec(ref_spec)
                        ref_spec.loader.exec_module(ref_mod)
                        rendered_ref = ref_mod.render()
                        self.assertNotIn('Alex', rendered_ref)
                        self.assertNotIn('north.test', rendered_ref)

                        # Untrusted user input and live values containing placeholder syntax must never be substituted.
                        untrusted_group = cli.group_help(('{owner}',), registry.DEV)
                        self.assertIn('{owner}', untrusted_group)
                        self.assertNotIn('Alex', untrusted_group)
                        untrusted_json = cli.help_data(('{owner}',), None, registry.DEV)
                        self.assertEqual(untrusted_json['path'], ['{owner}'])
                        untrusted_incomplete = cli.incomplete_guidance(('{owner}',), registry.DEV)
                        self.assertIn('{owner}', untrusted_incomplete)
                        live_desc = registry.PROJECT.describe(values=['{owner}'])
                        self.assertIn('{owner}', live_desc)
                        self.assertNotIn('Alex', live_desc)

                        # plan_only() renders ACTION_HELP effects with placeholders.
                        dir_spec = registry.by_path(('tasks', 'roles', 'director'))
                        dir_plan = cli.plan_only(dir_spec, ['start'], registry.operation(dir_spec, ['start']))
                        self.assertIn("Alex's SSH terminal", dir_plan)
                        self.assertNotIn('{owner}', dir_plan)
                        br_spec = registry.by_path(('host', 'browser'))
                        br_plan = cli.plan_only(br_spec, ['setup'], registry.operation(br_spec, ['setup']))
                        self.assertIn('seed the alex profile once', br_plan)
                        self.assertNotIn('{linux_user}', br_plan)

                        # om_admin_cli.show_lines() renders Capability.summary.
                        import om_admin_cli
                        shown = '\n'.join(om_admin_cli.show_lines({
                            'id': 'op-1', 'capability': 'dev.release.install', 'class': 'M', 'state': 'queued',
                            'created_at': '2026-11-10T01:00:00Z',
                        }))
                        self.assertIn("Alex's Ship it card", shown)
                        self.assertNotIn('{owner}', shown)

                        # Capability text fields render where read: Telegram cards (notice_label, _notice) and JSON.
                        import om_admin
                        import om_admin_store
                        for cap in caps.CAPABILITIES:
                            lbl = om_admin.notice_label(cap)
                            for token in registry.HELP_PLACEHOLDERS:
                                self.assertNotIn(token, lbl, f'leftover {token} in notice_label({cap.id})')

                        disruptive_cap = caps.Capability(
                            'dev.test.notice', 'D', "Update {owner}'s test target.", 'D', 'required',
                            {}, 'this machine', 'root', 'effect', 'readback',
                            notice="Requires {owner}'s confirmation for {linux_user}.",
                        )
                        self.assertEqual(om_admin.notice_label(disruptive_cap), "Update Alex's test target")

                        sent_cards = []
                        with tempfile.TemporaryDirectory() as tmp:
                            tmp_root = pathlib.Path(tmp)
                            store = om_admin_store.Store(tmp_root / 'admin-store', anchor=tmp_root / 'admin-anchor')
                            store.init()
                            op_rec = store.create({
                                'id': 'op-a1b2c3d4e5f6',
                                'capability': 'dev.orca.maintain',
                                'class': 'D',
                                'state': 'requested',
                                'args': {},
                            })
                            admin = om_admin.Admin(
                                store,
                                registered={},
                                relay=lambda req: (sent_cards.append(req), {'ok': True, 'message_id': 77})[1],
                            )
                            admin._notice(op_rec, disruptive_cap)
                        self.assertEqual(len(sent_cards), 1)
                        card_html = sent_cards[0]['text_html']
                        self.assertIn('Alex', card_html)
                        self.assertIn('alex', card_html)
                        for token in registry.HELP_PLACEHOLDERS:
                            self.assertNotIn(token, card_html, f'leftover {token} in Telegram notice card')

                        # Public-defaults rendering uses owner wording even under second-owner settings.
                        pub_cap = caps.get('dev.config.replace').describe(public_defaults=True)
                        self.assertIn("the owner's verified REPLACE", pub_cap['summary'])
                        self.assertNotIn('j3w1', pub_cap['summary'])
                        self.assertIn(
                            "the owner's verified REPLACE",
                            caps.get('dev.config.replace').rendered('summary', public_defaults=True),
                        )

                    cap_rows = caps.table()
                    for row in cap_rows:
                        blob = json.dumps(row, sort_keys=True)
                        for token in registry.HELP_PLACEHOLDERS:
                            self.assertNotIn(token, blob, f'leftover {token} in capability {row["id"]}')
                        if label == 'second-owner':
                            checked = copy.deepcopy(row)
                            if row['id'] == 'dev.pins.publish':
                                # Upstream OS repository name.
                                self.assertEqual(checked.pop('targets'), 'j3w1/os tool versions')
                            elif row['id'] in ('secrets.tree', 'secrets.recovery'):
                                # Existing vault project name in _FIXED_VAULT_DOMAINS (not the owner);
                                # every other field and choice of both capabilities stays checked.
                                domain_choices = checked['inputs']['domain']['choices']
                                self.assertIn('j3w1', domain_choices)
                                checked['inputs']['domain']['choices'] = [c for c in domain_choices if c != 'j3w1']
                            checked_blob = json.dumps(checked, sort_keys=True)
                            self.assertNotIn('j3w1', checked_blob, f'j3w1 leaked into capability {row["id"]}')

                    if label == 'default':
                        got_caps = {
                            row['id']: hashlib.sha256(json.dumps(row, sort_keys=True).encode('utf-8')).hexdigest()[:16]
                            for row in cap_rows
                        }
                        self.assertEqual(got_caps, ED072FD0_CAPS_DIGESTS)
                    else:
                        caps_blob = json.dumps(cap_rows)
                        self.assertIn('GET /user readback == alex-dev', caps_blob)
                        self.assertIn('login must equal alex-dev', caps_blob)
                        self.assertIn("Alex's Ship it card", caps_blob)
                        self.assertIn("Alex's DRAINED card", caps_blob)
                        self.assertIn('/personal/github/alex-dev/', caps_blob)


if __name__ == '__main__':
    unittest.main()
