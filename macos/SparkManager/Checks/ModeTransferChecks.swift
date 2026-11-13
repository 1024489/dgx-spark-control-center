import Foundation
import SparkCore

func modeTransferChecks() throws {
    func decode<T: Decodable>(_ raw: [String: Any]) throws -> T {
        try RPCCodec.decode(JSONSerialization.data(withJSONObject: ["version":1,"id":"transfer","ok":true,"result":raw]),requestID:"transfer")
    }
    func catalog(_ revision: Int? = 7, protected: Bool = true, pairMembers: [String:String] = ["local-a":"engine","local-b":"engine"], driver: String = "legacy_engine", primary: String = "local-a", actions: [String] = ["start","stop"]) throws -> ServiceCatalog {
        var raw: [String:Any] = ["nodes":["local-a":["label":"本地一","role":"spark","online":true],"local-b":["label":"本地二","role":"spark","online":true],"guard":["label":"保护节点","role":"guard","online":true]],"services":[
            "local-vector":["label":"向量","node":"local-a","members":["local-a":"embed"],"allocations":["local-a":8],"state":"running","protected":protected,"driver":"legacy_engine","actions":["start","stop"],"depends_on":[]],
            "local-pair":["label":"双机","node":primary,"members":pairMembers,"allocations":["local-a":40,"local-b":40],"state":"stopped","protected":false,"driver":driver,"actions":actions,"depends_on":[]]]]
        if let revision { raw["registry_revision"] = revision }
        return try decode(raw)
    }
    let local = try catalog()
    let mode: ModeRevision = try decode(["id":"private-source-id","name":"机密名称 10.8.1.1","description":"TOKEN_NEVER_EXPORT","scope":["local-b","local-a"],"desired":["local-vector":"running","local-pair":"running"],"revision":3,"catalog_revision":7])
    let template = try ModeTransferTemplate(exporting:mode,catalog:local)
    let data = try template.encoded(), text = String(decoding:data,as:UTF8.self)
    for secret in [mode.id,mode.name,mode.description,"local-a","local-b","local-vector","local-pair","10.8.1.1","embed","本地一"] {
        expect(!text.contains(secret),"匿名模板不含源名称、地址、ID或绑定："+secret)
    }
    expect(template.deviceCount == 2 && template.targets.count == 2,"匿名模板保留设备槽位及服务数量")
    let vector = template.targets.first(where: { $0.isProtected })!, pair = template.targets.first(where: { !$0.isProtected })!
    expect(vector.devices == [1] && pair.devices == [1,2],"保留受保护和多机服务的参与关系")
    expect(vector.primaryDevice == 1 && pair.primaryDevice == 1,"匿名模板保留主节点分工")
    let restored = try ModeTransferTemplate(data:data)
    let roundtrip = try restored.encoded()
    expect(roundtrip == data,"匿名模板规范编码往返稳定")
    let devices=[1:"local-a",2:"local-b"], services=[vector.id:"local-vector",pair.id:"local-pair"]
    let draft = try restored.mappedDraft(name:"导入后新名称",description:"本地说明",devices:devices,services:services,catalog:local)
    let payload = try draft.parameters(editing:nil,catalog:local)
    expect(draft.scope == ["local-a","local-b"] && draft.desired == mode.desired,"显式映射重建本地目标")
    expect(payload["catalog_revision"] == .int(7) && payload["mode_id"] == nil && payload["expected_revision"] == nil,"导入只创建绑定当前目录的新模式")
    rejects("导入必须完成所有设备映射") { _ = try restored.mappedDraft(name:"名称",description:"",devices:[1:"local-a"],services:services,catalog:local) }
    rejects("导入拒绝多余映射") { _ = try restored.mappedDraft(name:"名称",description:"",devices:devices.merging([3:"local-a"]){$1},services:services,catalog:local) }
    rejects("不同设备槽位不能合并") { _ = try restored.mappedDraft(name:"名称",description:"",devices:[1:"local-a",2:"local-a"],services:services,catalog:local) }
    rejects("保护节点不能作为资源设备") { _ = try restored.mappedDraft(name:"名称",description:"",devices:[1:"guard",2:"local-b"],services:services,catalog:local) }
    rejects("导入必须完成服务映射") { _ = try restored.mappedDraft(name:"名称",description:"",devices:devices,services:[vector.id:"local-vector"],catalog:local) }
    rejects("不同服务槽位不能合并") { _ = try restored.mappedDraft(name:"名称",description:"",devices:devices,services:[vector.id:"local-vector",pair.id:"local-vector"],catalog:local) }
    rejects("服务参与节点必须吻合映射设备") { _ = try restored.mappedDraft(name:"名称",description:"",devices:[1:"local-b",2:"local-a"],services:services,catalog:local) }
    rejects("多机模板不能映射为单机服务") { _ = try restored.mappedDraft(name:"名称",description:"",devices:devices,services:services,catalog:catalog(pairMembers:["local-a":"engine"])) }
    rejects("受保护服务不能映射为不受保护服务") { _ = try restored.mappedDraft(name:"名称",description:"",devices:devices,services:services,catalog:catalog(protected:false)) }
    rejects("同一多机成员集合不能颠倒主节点分工") { _ = try restored.mappedDraft(name:"名称",description:"",devices:devices,services:services,catalog:catalog(primary:"local-b")) }
    rejects("服务类型不能被映射替换") { _ = try restored.mappedDraft(name:"名称",description:"",devices:devices,services:services,catalog:catalog(driver:"legacy_video")) }
    rejects("服务当前缺少启动能力不能导入目标") { _ = try restored.mappedDraft(name:"名称",description:"",devices:devices,services:services,catalog:catalog(actions:[])) }
    rejects("导入新名称仍须有效") { _ = try restored.mappedDraft(name:" ",description:"",devices:devices,services:services,catalog:local) }
    rejects("无效目录修订不能导入") { _ = try restored.mappedDraft(name:"名称",description:"",devices:devices,services:services,catalog:catalog(0)) }
    rejects("不能从已漂移目录导出服务元数据") { _ = try ModeTransferTemplate(exporting:mode,catalog:catalog(8)) }
    let future: ModeRevision = try decode(["id":"future","name":"名称","description":"","scope":["local-a"],"desired":["local-vector":"running"],"revision":1,"catalog_revision":7,"credential_ref":"private"])
    rejects("未来未知模式字段不能静默丢弃导出") { _ = try ModeTransferTemplate(exporting:future,catalog:local) }
    let raw = try JSONSerialization.jsonObject(with:data) as! [String:Any]
    var stoppedRaw = raw
    var stoppedTargets = stoppedRaw["targets"] as! [[String:Any]]
    stoppedTargets[vector.id-1]["protected"] = false; stoppedTargets[vector.id-1]["state"] = "stopped"
    stoppedRaw["targets"] = stoppedTargets
    let stoppedTemplate = try ModeTransferTemplate(data:JSONSerialization.data(withJSONObject:stoppedRaw))
    rejects("缺失目录修订不能跳过本地受保护服务的停止校验") { _ = try stoppedTemplate.mappedDraft(name:"名称",description:"",devices:devices,services:services,catalog:catalog(nil)) }
    rejects("缺失目录修订不能生成未绑定草稿") { _ = try restored.mappedDraft(name:"名称",description:"",devices:devices,services:services,catalog:catalog(nil)) }
    func rejecting(_ label:String,_ change:(inout [String:Any])->Void) {
        var bad=raw;change(&bad)
        rejects(label) { _ = try ModeTransferTemplate(data:JSONSerialization.data(withJSONObject:bad)) }
    }
    rejecting("拒绝未知未来模板版本") { $0["version"]=2 }
    rejecting("拒绝布尔值冒充模板版本") { $0["version"]=true }
    rejecting("拒绝未知格式") { $0["format"]="other" }
    rejecting("拒绝额外密钥或地址字段") { $0["credential_ref"]="private" }
    rejecting("拒绝零设备") { $0["device_count"]=0 }
    rejecting("拒绝过多设备") { $0["device_count"]=33 }
    rejecting("拒绝空服务") { $0["targets"]=[] }
    rejecting("拒绝过多服务") { $0["targets"]=Array(repeating:($0["targets"] as! [[String:Any]])[0],count:129) }
    for key in ["slot","driver","protected","state","devices","unexpected"] {
        rejecting("拒绝目标无效字段："+key) { value in
            var targets=value["targets"] as! [[String:Any]]
            targets[0][key] = ["slot":99,"driver":"shell","protected":"yes","state":"paused","devices":[3],"unexpected":"token"][key]!
            value["targets"]=targets
        }
    }
    rejecting("主节点槽位须属于该服务参与者") { value in var targets=value["targets"] as! [[String:Any]];targets[vector.id-1]["primary_device"]=2;value["targets"]=targets }
    rejecting("拒绝重复目标槽位") { value in var targets=value["targets"] as! [[String:Any]];targets[1]["slot"]=1;value["targets"]=targets }
    rejecting("拒绝重复设备参与者") { value in var targets=value["targets"] as! [[String:Any]];targets[0]["devices"]=[1,1];value["targets"]=targets }
    rejecting("拒绝受保护服务停止") { value in var targets=value["targets"] as! [[String:Any]];targets[vector.id-1]["state"]="stopped";value["targets"]=targets }
    rejects("模板文件大小有界") { _ = try ModeTransferTemplate(data:Data(repeating:32,count:128*1024+1)) }
    rejects("损坏JSON不能导入") { _ = try ModeTransferTemplate(data:Data("{".utf8)) }
}
