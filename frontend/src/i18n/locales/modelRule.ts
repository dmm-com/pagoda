import { defineMessages } from "../defineMessages";

export const modelRuleMessages = defineMessages({
  ja: {
    // ModelRuleListPage / ModelRuleList
    "modelRule.list.title": "モデルの制約一覧",
    "modelRule.list.createButton": "新規ルールを追加",
    "modelRule.list.empty": "モデルの制約はまだありません",
    "modelRule.list.column.name": "ルール名",
    "modelRule.list.column.note": "備考",
    "modelRule.list.column.attributes": "属性数",
    "modelRule.list.column.actions": "操作",
    "modelRule.list.edit": "編集",
    "modelRule.list.delete": "削除",
    "modelRule.list.confirmDelete":
      "このルールを削除しますか？ 既に作成済みのモデルの属性は削除されません。",
    "modelRule.list.deleteSuccess": "ルールを削除しました",
    "modelRule.list.deleteFailed": "ルールの削除に失敗しました",

    // ModelRuleEditPage / ModelRuleForm
    "modelRule.target": "モデルの制約",
    "modelRule.edit.breadcrumb": "モデルの制約編集",
    "modelRule.edit.createTitle": "新規モデルの制約の作成",
    "modelRule.edit.errorDetail": '詳細: "{{message}}"',
    "modelRule.form.name": "ルール名",
    "modelRule.form.nameRequired": "ルール名は必須です",
    "modelRule.form.note": "備考",
    "modelRule.form.attributes": "属性定義",
    "modelRule.form.attrName": "属性名",
    "modelRule.form.attrNameRequired": "属性名は必須です",
    "modelRule.form.attrType": "属性型",
    "modelRule.form.referral": "参照先モデル(複数可)",
    "modelRule.form.referralRequired": "参照先モデルを指定してください",
    "modelRule.form.defaultValue": "デフォルト値",
    "modelRule.form.defaultValueUnsupported":
      "配列型の属性にはデフォルト値を設定できません",
    "modelRule.form.booleanEmpty": "未設定",
    "modelRule.form.addAttribute": "属性を追加",
    "modelRule.form.removeAttribute": "この属性を削除",
    "modelRule.form.reorderHeader": "並び替え",
    "modelRule.form.reorderAttribute": "属性をドラッグして並び替え",
    "modelRule.form.selectPlaceholder": "モデルを選択",
    "modelRule.form.confirmLeave":
      "編集した内容は失われてしまいますが、このページを離れてもよろしいですか？",
  },
  en: {
    // ModelRuleListPage / ModelRuleList
    "modelRule.list.title": "Model rules",
    "modelRule.list.createButton": "Add new rule",
    "modelRule.list.empty": "No model rules yet",
    "modelRule.list.column.name": "Rule name",
    "modelRule.list.column.note": "Note",
    "modelRule.list.column.attributes": "Attributes",
    "modelRule.list.column.actions": "Actions",
    "modelRule.list.edit": "Edit",
    "modelRule.list.delete": "Delete",
    "modelRule.list.confirmDelete":
      "Delete this rule? Attributes already created on models are kept.",
    "modelRule.list.deleteSuccess": "The rule has been deleted",
    "modelRule.list.deleteFailed": "Failed to delete the rule",

    // ModelRuleEditPage / ModelRuleForm
    "modelRule.target": "Model rule",
    "modelRule.edit.breadcrumb": "Edit model rule",
    "modelRule.edit.createTitle": "Create a new model rule",
    "modelRule.edit.errorDetail": 'Details: "{{message}}"',
    "modelRule.form.name": "Rule name",
    "modelRule.form.nameRequired": "Rule name is required",
    "modelRule.form.note": "Note",
    "modelRule.form.attributes": "Attribute definitions",
    "modelRule.form.attrName": "Attribute name",
    "modelRule.form.attrNameRequired": "Attribute name is required",
    "modelRule.form.attrType": "Attribute type",
    "modelRule.form.referral": "Referred models (multiple allowed)",
    "modelRule.form.referralRequired": "Specify the referred models",
    "modelRule.form.defaultValue": "Default value",
    "modelRule.form.defaultValueUnsupported":
      "Default values cannot be set for array types",
    "modelRule.form.booleanEmpty": "Not set",
    "modelRule.form.addAttribute": "Add attribute",
    "modelRule.form.removeAttribute": "Remove this attribute",
    "modelRule.form.reorderHeader": "Reorder",
    "modelRule.form.reorderAttribute": "Drag to reorder attribute",
    "modelRule.form.selectPlaceholder": "Select models",
    "modelRule.form.confirmLeave":
      "Any changes you made will be lost. Are you sure you want to leave this page?",
  },
});
