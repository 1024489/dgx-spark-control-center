// 来自协调0.27 Python协议的隔离夹具，不含真实节点或凭据。
let downloadFixtureJSON = #"""
{
  "catalog": {
    "catalog": {
      "node_id": "worker",
      "generation": "owner-one",
      "expected_boot": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
      "policy_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "component_digest": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
      "transport_pin": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",
      "roots": {
        "weights": {
          "path": "/private/downloads",
          "identity": {
            "device": 1,
            "inode": 2
          }
        }
      },
      "allowed_hosts": [
        "models.example.org"
      ],
      "reserve_bytes": 1073741824,
      "enabled": true
    },
    "can_download": true
  },
  "plan": {
    "actor": "uid:501",
    "available_bytes": null,
    "checked_at": 1000.125,
    "deployable": false,
    "expires_at": 1120.125,
    "file_count": 1,
    "manifest": {
      "files": [
        {
          "path": "model.bin",
          "sha256": "9c56cc51b374c3ba189210d5b6d4bf57790d351c96c47c02190ecf1e430635ab",
          "size": 8,
          "url": "https://models.example.org/file"
        }
      ],
      "schema_version": 1,
      "source_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    },
    "manifest_sha256": "6f76871e04a7708eedaed57baca26e41215cd6a7e937f0a202f6dbebc5ccad97",
    "node_id": "worker",
    "plan_sha256": "8751209da2d8b39e51e7858f4f23389d95edaa1189c8b1ff3c9fa110e2efa2e0",
    "registry_revision": 1,
    "registry_sha256": "d2e7ddc4b9b11e6c54088dac73c3f790dd1701709dddac0406ae08250e52b901",
    "reserve_bytes": 1073741824,
    "root_id": "weights",
    "spec": {
      "allowed_hosts": [
        "models.example.org"
      ],
      "component_digest": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
      "expected_boot": "11111111-2222-3333-4444-555555555555",
      "generation": "owner-one",
      "node_id": "worker",
      "policy_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "reserve_bytes": 1073741824,
      "root": {
        "identity": {
          "device": 1,
          "inode": 2
        },
        "path": "/private/downloads"
      },
      "root_id": "weights",
      "transport_pin": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
    },
    "total_bytes": 8,
    "version": 1
  },
  "integral_plan": {
    "actor": "uid:501",
    "available_bytes": null,
    "checked_at": 1000.0,
    "deployable": false,
    "expires_at": 1120.0,
    "file_count": 1,
    "manifest": {
      "files": [
        {
          "path": "model.bin",
          "sha256": "9c56cc51b374c3ba189210d5b6d4bf57790d351c96c47c02190ecf1e430635ab",
          "size": 8,
          "url": "https://models.example.org/file"
        }
      ],
      "schema_version": 1,
      "source_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    },
    "manifest_sha256": "6f76871e04a7708eedaed57baca26e41215cd6a7e937f0a202f6dbebc5ccad97",
    "node_id": "worker",
    "plan_sha256": "408b3e6843b9273dfa697b23342e18c504343c9a10d09746d7d75b8ac2eee73b",
    "registry_revision": 1,
    "registry_sha256": "d2e7ddc4b9b11e6c54088dac73c3f790dd1701709dddac0406ae08250e52b901",
    "reserve_bytes": 1073741824,
    "root_id": "weights",
    "spec": {
      "allowed_hosts": [
        "models.example.org"
      ],
      "component_digest": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
      "expected_boot": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
      "generation": "owner-one",
      "node_id": "worker",
      "policy_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "reserve_bytes": 1073741824,
      "root": {
        "identity": {
          "device": 1,
          "inode": 2
        },
        "path": "/private/downloads"
      },
      "root_id": "weights",
      "transport_pin": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
    },
    "total_bytes": 8,
    "version": 1
  },
  "paused_task": {
    "id": "baf50c4a48e948b2bad7bf9303c30ec9",
    "actor": "uid:501",
    "idem_key": "download",
    "action": "download_model",
    "payload": {
      "checked_at": 1000.125,
      "manifest": {
        "files": [
          {
            "path": "model.bin",
            "sha256": "9c56cc51b374c3ba189210d5b6d4bf57790d351c96c47c02190ecf1e430635ab",
            "size": 8,
            "url": "https://models.example.org/file"
          }
        ],
        "schema_version": 1,
        "source_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      },
      "node_id": "worker",
      "plan_sha256": "8751209da2d8b39e51e7858f4f23389d95edaa1189c8b1ff3c9fa110e2efa2e0",
      "root_id": "weights"
    },
    "status": "paused",
    "created_at": 1000.125
  },
  "paused_checkpoints": {
    "download-intent": {
      "action_id": "382bc533448f41c4aeeed4759377f918",
      "call_id": "619a8260dbba41b8a57475c37a92bae0",
      "method": "download.run",
      "request_sha256": "721e1f59b111a28ef209accba3efea60f39b060d5bd28d9ca7dc4a54cf2097ae",
      "started_at": 1000.125
    },
    "download-plan": {
      "manifest_sha256": "6f76871e04a7708eedaed57baca26e41215cd6a7e937f0a202f6dbebc5ccad97",
      "node_id": "worker",
      "plan_sha256": "8751209da2d8b39e51e7858f4f23389d95edaa1189c8b1ff3c9fa110e2efa2e0",
      "request_sha256": "721e1f59b111a28ef209accba3efea60f39b060d5bd28d9ca7dc4a54cf2097ae",
      "root_id": "weights",
      "total_bytes": 8
    },
    "download-result": {
      "action_id": "382bc533448f41c4aeeed4759377f918",
      "asset_id": null,
      "committed_bytes": 4,
      "deployable": false,
      "initialized": true,
      "manifest_sha256": "6f76871e04a7708eedaed57baca26e41215cd6a7e937f0a202f6dbebc5ccad97",
      "node_id": "worker",
      "node_state": "paused",
      "reason": "pause_requested",
      "report_revision": 3,
      "request_sha256": "721e1f59b111a28ef209accba3efea60f39b060d5bd28d9ca7dc4a54cf2097ae",
      "task_id": "baf50c4a48e948b2bad7bf9303c30ec9",
      "total_bytes": 8,
      "updated_at": 1000.125
    }
  },
  "resume_plan": {
    "actor": "uid:501",
    "checked_at": 1000.125,
    "command_id": null,
    "committed_bytes": 4,
    "dispatched": true,
    "expected_boot": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    "expires_at": 1120.125,
    "generation": "owner-one",
    "method": "download.resume",
    "node_id": "worker",
    "node_state": "paused",
    "original_plan_sha256": "8751209da2d8b39e51e7858f4f23389d95edaa1189c8b1ff3c9fa110e2efa2e0",
    "plan_sha256": "f511f265e0eb8ce55053ba8627d1f0a3e2a06d8ac00f80f87796f451f2a7c8ad",
    "report_revision": 3,
    "request_sha256": "721e1f59b111a28ef209accba3efea60f39b060d5bd28d9ca7dc4a54cf2097ae",
    "root_id": "weights",
    "task_id": "baf50c4a48e948b2bad7bf9303c30ec9",
    "total_bytes": 8,
    "version": 1
  },
  "resume_control": {
    "id": "4df819fc27414e82ba9f4c6e8d083ee1",
    "actor": "uid:501",
    "idem_key": "resume",
    "action": "resume_download",
    "payload": {
      "checked_at": 1000.125,
      "plan_sha256": "f511f265e0eb8ce55053ba8627d1f0a3e2a06d8ac00f80f87796f451f2a7c8ad",
      "task_id": "baf50c4a48e948b2bad7bf9303c30ec9"
    },
    "status": "succeeded",
    "created_at": 1000.125
  },
  "succeeded_task": {
    "id": "baf50c4a48e948b2bad7bf9303c30ec9",
    "actor": "uid:501",
    "idem_key": "download",
    "action": "download_model",
    "payload": {
      "checked_at": 1000.125,
      "manifest": {
        "files": [
          {
            "path": "model.bin",
            "sha256": "9c56cc51b374c3ba189210d5b6d4bf57790d351c96c47c02190ecf1e430635ab",
            "size": 8,
            "url": "https://models.example.org/file"
          }
        ],
        "schema_version": 1,
        "source_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      },
      "node_id": "worker",
      "plan_sha256": "8751209da2d8b39e51e7858f4f23389d95edaa1189c8b1ff3c9fa110e2efa2e0",
      "root_id": "weights"
    },
    "status": "succeeded",
    "created_at": 1000.125
  },
  "succeeded_checkpoints": {
    "download-current-intent": {
      "action_id": "382bc533448f41c4aeeed4759377f918",
      "call_id": "7959a77156c441b580a55ce218f424d6",
      "control_task_id": "4df819fc27414e82ba9f4c6e8d083ee1",
      "expected_boot": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
      "expected_report_revision": 3,
      "method": "download.resume",
      "request_sha256": "721e1f59b111a28ef209accba3efea60f39b060d5bd28d9ca7dc4a54cf2097ae",
      "started_at": 1000.125
    },
    "download-intent": {
      "action_id": "382bc533448f41c4aeeed4759377f918",
      "call_id": "619a8260dbba41b8a57475c37a92bae0",
      "method": "download.run",
      "request_sha256": "721e1f59b111a28ef209accba3efea60f39b060d5bd28d9ca7dc4a54cf2097ae",
      "started_at": 1000.125
    },
    "download-plan": {
      "manifest_sha256": "6f76871e04a7708eedaed57baca26e41215cd6a7e937f0a202f6dbebc5ccad97",
      "node_id": "worker",
      "plan_sha256": "8751209da2d8b39e51e7858f4f23389d95edaa1189c8b1ff3c9fa110e2efa2e0",
      "request_sha256": "721e1f59b111a28ef209accba3efea60f39b060d5bd28d9ca7dc4a54cf2097ae",
      "root_id": "weights",
      "total_bytes": 8
    },
    "download-result": {
      "action_id": "382bc533448f41c4aeeed4759377f918",
      "asset_id": "baf50c4a48e948b2bad7bf9303c30ec9",
      "committed_bytes": 8,
      "deployable": false,
      "initialized": true,
      "manifest_sha256": "6f76871e04a7708eedaed57baca26e41215cd6a7e937f0a202f6dbebc5ccad97",
      "node_id": "worker",
      "node_state": "succeeded",
      "reason": null,
      "report_revision": 4,
      "request_sha256": "721e1f59b111a28ef209accba3efea60f39b060d5bd28d9ca7dc4a54cf2097ae",
      "task_id": "baf50c4a48e948b2bad7bf9303c30ec9",
      "total_bytes": 8,
      "updated_at": 1000.125
    },
    "download-verify-intent": {
      "request": {
        "id": "a8b8ac45d7e4469f9c2d936a7181e203",
        "method": "download.verify",
        "params": {
          "action_id": "382bc533448f41c4aeeed4759377f918",
          "expected_boot": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
          "generation": "owner-one",
          "node_id": "worker",
          "request_sha256": "721e1f59b111a28ef209accba3efea60f39b060d5bd28d9ca7dc4a54cf2097ae",
          "task_id": "baf50c4a48e948b2bad7bf9303c30ec9"
        },
        "version": 1
      },
      "started_at": 1000.125
    }
  },
  "asset": {
    "seq": 1,
    "asset_id": "baf50c4a48e948b2bad7bf9303c30ec9",
    "deployable": false,
    "download_verified": true,
    "file_count": 1,
    "manifest_sha256": "6f76871e04a7708eedaed57baca26e41215cd6a7e937f0a202f6dbebc5ccad97",
    "node_id": "worker",
    "registered_at": 1000.125,
    "root_id": "weights",
    "source_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "total_bytes": 8,
    "verified_at": 1000.125,
    "manifest": {
      "files": [
        {
          "path": "model.bin",
          "sha256": "9c56cc51b374c3ba189210d5b6d4bf57790d351c96c47c02190ecf1e430635ab",
          "size": 8,
          "url": "https://models.example.org/file"
        }
      ],
      "schema_version": 1,
      "source_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    },
    "receipt": {
      "deployable": false,
      "directories": {
        "": [
          1,
          3,
          4096,
          5,
          6
        ]
      },
      "download_verified": true,
      "files": [
        {
          "identity": [
            1,
            4,
            8,
            5,
            6
          ],
          "path": "model.bin",
          "sha256": "9c56cc51b374c3ba189210d5b6d4bf57790d351c96c47c02190ecf1e430635ab",
          "size": 8
        }
      ],
      "manifest_sha256": "6f76871e04a7708eedaed57baca26e41215cd6a7e937f0a202f6dbebc5ccad97",
      "payload_path": "/private/downloads/download-baf50c4a48e948b2bad7bf9303c30ec9/payload",
      "schema_version": 1,
      "source_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "task_id": "baf50c4a48e948b2bad7bf9303c30ec9",
      "total_bytes": 8
    }
  },
  "assets": [
    {
      "seq": 1,
      "asset_id": "baf50c4a48e948b2bad7bf9303c30ec9",
      "deployable": false,
      "download_verified": true,
      "file_count": 1,
      "manifest_sha256": "6f76871e04a7708eedaed57baca26e41215cd6a7e937f0a202f6dbebc5ccad97",
      "node_id": "worker",
      "registered_at": 1000.125,
      "root_id": "weights",
      "source_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "total_bytes": 8,
      "verified_at": 1000.125
    }
  ]
}
"""#

// 由0.27候选公开tasks.list/get生成的隔离元数据夹具，不执行下载。
let downloadReferenceFixtureJSON = #"""
{
  "listed": {
    "id": "7aaab011c9044aef9d642c1af35261ae",
    "actor": "uid:501",
    "idem_key": "reference-projection-fixture",
    "action": "download_model",
    "payload": {
      "checked_at": 1000.125,
      "node_id": "worker",
      "plan_sha256": "8751209da2d8b39e51e7858f4f23389d95edaa1189c8b1ff3c9fa110e2efa2e0",
      "root_id": "weights",
      "manifest_summary": {
        "source_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "file_count": 1
      }
    },
    "status": "queued",
    "created_at": 1794581950.290379
  },
  "detail": {
    "id": "7aaab011c9044aef9d642c1af35261ae",
    "actor": "uid:501",
    "idem_key": "reference-projection-fixture",
    "action": "download_model",
    "payload": {
      "checked_at": 1000.125,
      "manifest": {
        "files": [
          {
            "path": "model.bin",
            "sha256": "9c56cc51b374c3ba189210d5b6d4bf57790d351c96c47c02190ecf1e430635ab",
            "size": 8,
            "url": "https://models.example.org/file"
          }
        ],
        "schema_version": 1,
        "source_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      },
      "node_id": "worker",
      "plan_sha256": "8751209da2d8b39e51e7858f4f23389d95edaa1189c8b1ff3c9fa110e2efa2e0",
      "root_id": "weights"
    },
    "status": "queued",
    "created_at": 1794581950.290379
  }
}
"""#
