const fs=require('node:fs'), vm=require('node:vm'), assert=require('node:assert/strict');
class Element {
 constructor(){this.children=[];this.textContent='';this.hidden=false;this.header={replaceChildren(){},appendChild(){}};}
 appendChild(x){this.children.push(x);return x;}
 replaceChildren(){this.children=[];}
 closest(){return {querySelector:()=>this.header};}
}
const nodes=new Map();
const document={createElement:()=>new Element(),getElementById:id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);}};
const context={window:{},document};
vm.runInNewContext(fs.readFileSync('static/vision/js/rack_result_tables.js','utf8'),context);
const api=context.window.rackResultTables;
for(const count of [1,2,3]){
 const names=['P1','P2','P3'].slice(0,count), measurement={algorithm_version:'rivet_absolute_v2',coordinateSystem:'camera',unit:'mm',success:true,registration:{quality_passed:true},points:names.map(name=>({name,xyz:[1,2,3],success:true}))};
 const robot={success:true,offsets:names.map(()=>[4,5,6])};
 const body=new Element();api.robotOffsets(body,measurement,robot,names);
 assert.equal(body.children.length,count);
 assert.equal(body.children.at(-1).children[3].textContent,'6.000');
 if(count===3){assert.match(body.children[1].children[0].textContent,/中横杆/);assert.match(body.children[2].children[0].textContent,/下横杆/);}
 api.history({result:measurement,reference:{measurement},robot_result:robot,detection_only:count===3});
 assert.equal(nodes.get('dpXyzBody').children.length,count);
 assert.equal(nodes.get('dpRobotBody').children.length,count);
}
const old={algorithm_version:'rivet_relative_v1',coordinateSystem:'camera',unit:'mm',success:true,registration:{quality_passed:true},points:['P1','P2','P3'].map(name=>({name,xyz:[1,2,3],success:true}))};
api.history({result:old,reference:{measurement:old},robot_result:{success:true,offsets:[[0,0,0],[0,0,0]]}});
assert.equal(nodes.get('dpXyzBody').children.length,2);
assert.equal(nodes.get('dpRobotBody').children.length,2);
assert.doesNotMatch(nodes.get('dpHistoryMeaning').textContent,/固定参照|相对 3 号/);
console.log('PASS: 2/3/4-layer display, third offset, legacy history labels');
