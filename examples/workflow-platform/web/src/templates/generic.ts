import type { WorkflowIR } from '../types/workflow-ir';

/** 通用事项审批起步模板：纯编排积木（条件 + 审批 + 结束），不依赖任何预注册工具或助手。 */
export const GENERIC_APPROVAL_IR: WorkflowIR = {
  "schema_version": "1.0",
  "workflow_id": "generic_approval",
  "title": "通用事项审批",
  "description": "适合任意业务事项的通用审批流程：金额达到 1 万由部门负责人审批，未达阈值自动通过。",
  "input_schema": {
    "type": "object",
    "properties": {
      "request_title": {
        "type": "string",
        "title": "事项标题"
      },
      "amount": {
        "type": "number",
        "title": "涉及金额"
      }
    },
    "required": [
      "request_title",
      "amount"
    ]
  },
  "output_schema": {
    "type": "object",
    "properties": {
      "request_title": {
        "type": "string"
      },
      "amount": {
        "type": "number"
      },
      "branch": {
        "type": "string"
      }
    }
  },
  "nodes": [
    {
      "id": "start",
      "type": "start",
      "config": {
        "title": "开始"
      }
    },
    {
      "id": "amount_check",
      "type": "condition",
      "config": {
        "title": "金额分级",
        "branches": [
          {
            "handle": "high",
            "label": "大额事项(≥1万)",
            "combinator": "or",
            "conditions": [
              {
                "left": {
                  "type": "ref",
                  "content": [
                    "start",
                    "amount"
                  ]
                },
                "op": "gte",
                "right": {
                  "type": "constant",
                  "content": 10000
                }
              }
            ]
          }
        ]
      },
      "output_schema": {
        "type": "object",
        "properties": {
          "branch": {
            "type": "string",
            "title": "命中分支"
          }
        }
      }
    },
    {
      "id": "manager_approval",
      "type": "approval",
      "config": {
        "title": "负责人审批",
        "approver_role": "dept_manager",
        "payload_fields": [
          "request_title",
          "amount"
        ],
        "allowed_decisions": [
          "approve",
          "reject"
        ],
        "timeout_hours": 24
      },
      "output_schema": {
        "type": "object",
        "properties": {
          "decision": {
            "type": "string",
            "title": "审批决策"
          },
          "comment": {
            "type": "string",
            "title": "审批意见"
          }
        }
      }
    },
    {
      "id": "approved_end",
      "type": "end",
      "config": {
        "title": "审批通过结束",
        "outputs": {
          "request_title": {
            "type": "ref",
            "content": [
              "start",
              "request_title"
            ]
          },
          "amount": {
            "type": "ref",
            "content": [
              "start",
              "amount"
            ]
          },
          "branch": {
            "type": "ref",
            "content": [
              "amount_check",
              "branch"
            ]
          }
        }
      },
      "output_schema": {
        "type": "object",
        "properties": {
          "request_title": {
            "type": "string"
          },
          "amount": {
            "type": "number"
          },
          "branch": {
            "type": "string"
          }
        }
      }
    },
    {
      "id": "rejected_end",
      "type": "end",
      "config": {
        "title": "审批驳回结束",
        "outputs": {
          "request_title": {
            "type": "ref",
            "content": [
              "start",
              "request_title"
            ]
          },
          "amount": {
            "type": "ref",
            "content": [
              "start",
              "amount"
            ]
          },
          "branch": {
            "type": "ref",
            "content": [
              "amount_check",
              "branch"
            ]
          }
        }
      },
      "output_schema": {
        "type": "object",
        "properties": {
          "request_title": {
            "type": "string"
          },
          "amount": {
            "type": "number"
          },
          "branch": {
            "type": "string"
          }
        }
      }
    },
    {
      "id": "auto_end",
      "type": "end",
      "config": {
        "title": "免审通过结束",
        "outputs": {
          "request_title": {
            "type": "ref",
            "content": [
              "start",
              "request_title"
            ]
          },
          "amount": {
            "type": "ref",
            "content": [
              "start",
              "amount"
            ]
          },
          "branch": {
            "type": "ref",
            "content": [
              "amount_check",
              "branch"
            ]
          }
        }
      },
      "output_schema": {
        "type": "object",
        "properties": {
          "request_title": {
            "type": "string"
          },
          "amount": {
            "type": "number"
          },
          "branch": {
            "type": "string"
          }
        }
      }
    }
  ],
  "edges": [
    {
      "id": "edge_start_check",
      "source": "start",
      "target": "amount_check"
    },
    {
      "id": "edge_check_high",
      "source": "amount_check",
      "target": "manager_approval",
      "source_handle": "high"
    },
    {
      "id": "edge_check_default",
      "source": "amount_check",
      "target": "auto_end",
      "source_handle": "default"
    },
    {
      "id": "edge_approval_approve",
      "source": "manager_approval",
      "target": "approved_end",
      "source_handle": "approve"
    },
    {
      "id": "edge_approval_reject",
      "source": "manager_approval",
      "target": "rejected_end",
      "source_handle": "reject"
    }
  ],
  "limits": {
    "run_timeout_seconds": 300,
    "max_node_executions": 50
  },
  "ui": {
    "positions": {
      "start": {
        "x": 40,
        "y": 220
      },
      "amount_check": {
        "x": 300,
        "y": 220
      },
      "manager_approval": {
        "x": 580,
        "y": 100
      },
      "approved_end": {
        "x": 880,
        "y": 20
      },
      "rejected_end": {
        "x": 880,
        "y": 190
      },
      "auto_end": {
        "x": 580,
        "y": 340
      }
    }
  }
};
